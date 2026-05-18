"""
Fast single-company ingestion into an existing Knowledge Graph.
Supports both 10-K and 10-Q filings.

Uses batch embeddings, concurrent LLM summaries, and batched Neo4j writes
to maximize throughput.

Usage:
    .venv/bin/python ingest_single.py --company-dir data/costco
    .venv/bin/python ingest_single.py --company-dir data/diamondback --form-type 10-Q
"""

import argparse
import glob
import json
import os
import re
import textwrap
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv
from neo4j import GraphDatabase
from langchain_openai import OpenAIEmbeddings, ChatOpenAI
from langchain_text_splitters import RecursiveCharacterTextSplitter
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

# --- Config ---
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

embeddings_api = OpenAIEmbeddings(api_key=OPENAI_API_KEY)
chat_api = ChatOpenAI(api_key=OPENAI_API_KEY)
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

LLM_WORKERS = 8       # parallel LLM summary calls
EMBED_BATCH = 100      # texts per embed_documents() call

SECTION_TITLES = {
    "item1": "Business",
    "item1a": "Risk Factors",
    "item1b": "Unresolved Staff Comments",
    "item1c": "Cybersecurity",
    "item2": "Properties",
    "item3": "Legal Proceedings",
    "item4": "Mine Safety Disclosures",
    "item5": "Market for Registrant's Common Equity, Related Stockholder Matters and Issuer Purchases of Equity Securities",
    "item6": "[Reserved]",
    "item7": "Management's Discussion and Analysis of Financial Condition and Results of Operations",
    "item7a": "Quantitative and Qualitative Disclosures About Market Risk",
    "item8": "Financial Statements and Supplementary Data",
    "item9": "Changes in and Disagreements With Accountants on Accounting and Financial Disclosure",
    "item9a": "Controls and Procedures",
    "item9b": "Other Information",
    "item9c": "Disclosure Regarding Foreign Jurisdictions that Prevent Inspections",
    "item10": "Directors, Executive Officers and Corporate Governance",
    "item11": "Executive Compensation",
    "item12": "Security Ownership of Certain Beneficial Owners and Management and Related Stockholder Matters",
    "item13": "Certain Relationships and Related Transactions, and Director Independence",
    "item14": "Principal Accountant Fees and Services",
    "item15": "Exhibits and Financial Statement Schedules",
    "item16": "Form 10-K Summary",
}
SECTION_TITLES_10Q = {
    "part1_item1": "Financial Statements",
    "part1_item2": "Management's Discussion and Analysis of Financial Condition and Results of Operations",
    "part1_item3": "Quantitative and Qualitative Disclosures About Market Risk",
    "part1_item4": "Controls and Procedures",
    "part2_item1": "Legal Proceedings",
    "part2_item1a": "Risk Factors",
    "part2_item2": "Unregistered Sales of Equity Securities and Use of Proceeds",
    "part2_item3": "Defaults Upon Senior Securities",
    "part2_item4": "Mine Safety Disclosures",
    "part2_item5": "Other Information",
    "part2_item6": "Exhibits",
}

FORM_TYPE_CONFIG = {
    "10-K": {
        "section_titles": SECTION_TITLES,
        "json_glob": "form10k/*.json",
    },
    "10-Q": {
        "section_titles": SECTION_TITLES_10Q,
        "json_glob": "form10q/*.json",
    },
}

_PAGE_HEADER_RE = re.compile(
    r"^.{0,40}\|\s*\d{4}\s+Form\s+10-[KQ]\s*\|\s*\d+$", re.IGNORECASE
)

# --- Neo4j driver ---
_driver = GraphDatabase.driver(uri=NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))


def run(query, **kwargs):
    return _driver.execute_query(query, database_=NEO4J_DATABASE, **kwargs)


# --- Helpers (same as build_kg.py) ---
def slugify(text):
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"[\s-]+", "-", text)
    return text.strip("-")[:60]


def detect_subsections(section_text):
    if not section_text or not section_text.strip():
        return [("_intro", section_text or "")]
    lines = section_text.split("\n")
    subsections = []
    current_title = "_intro"
    current_lines = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            current_lines.append(line)
            continue
        if _PAGE_HEADER_RE.match(stripped):
            continue
        is_heading = (
            len(stripped) < 80
            and stripped[0].isupper()
            and not stripped.endswith((".", ",", ";", ":", "%"))
            and not re.search(r"\$\s*[\d,]+", stripped)
            and not re.match(r"^(Item\s+\d|Part\s+[IV])", stripped, re.IGNORECASE)
            and not re.match(r"^[\d\.\,\$\%\s]+$", stripped)
            and len(stripped.split()) <= 12
        )
        if is_heading:
            has_content_after = False
            for j in range(i + 1, min(i + 5, len(lines))):
                ns = lines[j].strip()
                if ns and not _PAGE_HEADER_RE.match(ns):
                    has_content_after = len(ns) >= 40
                    break
            if has_content_after:
                text = "\n".join(current_lines).strip()
                if text or current_title != "_intro":
                    subsections.append((current_title, text))
                current_title = stripped
                current_lines = []
                continue
        current_lines.append(line)
    text = "\n".join(current_lines).strip()
    if text or current_title != "_intro":
        subsections.append((current_title, text))
    if len(subsections) == 1 and subsections[0][0] == "_intro":
        return subsections
    if subsections and subsections[0][0] == "_intro" and len(subsections[0][1]) < 100:
        if len(subsections) > 1:
            merged = (subsections[0][1] + "\n\n" + subsections[1][1]).strip()
            subsections[1] = (subsections[1][0], merged)
            subsections.pop(0)
    return subsections


# ============================================================
# STEP 1: Chunks + embeddings (batched)
# ============================================================
def step_1_chunks(file_path, form_type="10-K"):
    print("\n=== STEP 1: Chunks ===")
    cfg = FORM_TYPE_CONFIG[form_type]
    items_to_process = list(cfg["section_titles"].keys())
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=2000, chunk_overlap=200, length_function=len
    )
    obj = json.load(open(file_path))
    form_id = obj.get("formId") or os.path.splitext(os.path.basename(file_path))[0]

    chunks = []
    for item in items_to_process:
        text = obj.get(item, "")
        if not text.strip():
            continue
        for sub_title, sub_text in detect_subsections(text):
            if not sub_text.strip():
                continue
            slug = slugify(sub_title) if sub_title != "_intro" else "intro"
            for seq, chunk_text in enumerate(splitter.split_text(sub_text)[:20]):
                chunks.append({
                    "text": chunk_text,
                    "item": item,
                    "subSection": sub_title,
                    "subSectionSlug": slug,
                    "chunkSeqId": seq,
                    "formId": form_id,
                    "chunkId": f"{form_id}-{item}-{slug}-chunk{seq:04d}",
                    "names": obj["names"],
                    "cik": obj["cik"],
                    "cusip6": obj["cusip6"],
                    "source": obj["source"],
                })
    print(f"  {len(chunks)} chunks prepared")

    # Ensure constraints
    run("CREATE CONSTRAINT unique_chunk IF NOT EXISTS FOR (c:Chunk) REQUIRE c.chunkId IS UNIQUE")

    # Batch MERGE chunks using UNWIND
    BATCH = 200
    for i in range(0, len(chunks), BATCH):
        batch = chunks[i : i + BATCH]
        run(
            """
            UNWIND $chunks AS c
            MERGE (ch:Chunk {chunkId: c.chunkId})
                ON CREATE SET
                    ch.names = c.names, ch.formId = c.formId,
                    ch.cik = c.cik, ch.cusip6 = c.cusip6,
                    ch.source = c.source, ch.item = c.item,
                    ch.subSection = c.subSection,
                    ch.subSectionSlug = c.subSectionSlug,
                    ch.chunkSeqId = c.chunkSeqId, ch.text = c.text
            """,
            chunks=batch,
        )
    print(f"  Merged {len(chunks)} chunk nodes")

    # Ensure Qdrant collection
    dims = len(embeddings_api.embed_query("test"))
    if not qdrant.collection_exists("chunks"):
        qdrant.create_collection(
            collection_name="chunks",
            vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
        )

    # Batch embed and store in Qdrant
    print(f"  Generating embeddings in batches of {EMBED_BATCH}...")
    # Get current max point id in Qdrant to avoid collisions
    try:
        coll_info = qdrant.get_collection("chunks")
        point_offset = coll_info.points_count
    except Exception:
        point_offset = 0

    texts = [c["text"] for c in chunks]
    for i in range(0, len(texts), EMBED_BATCH):
        batch_texts = texts[i : i + EMBED_BATCH]
        batch_chunks = chunks[i : i + EMBED_BATCH]
        embeddings = embeddings_api.embed_documents(batch_texts)
        points = [
            PointStruct(
                id=point_offset + i + j,
                vector=emb,
                payload={
                    "chunkId": c["chunkId"],
                    "formId": c["formId"],
                    "item": c["item"],
                    "subSectionSlug": c["subSectionSlug"],
                    "chunkSeqId": c["chunkSeqId"],
                },
            )
            for j, (c, emb) in enumerate(zip(batch_chunks, embeddings))
        ]
        qdrant.upsert(collection_name="chunks", points=points)
        print(f"    Embedded {min(i + EMBED_BATCH, len(texts))}/{len(texts)}")

    # NEXT linked-list relationships
    print("  Creating NEXT relationships...")
    sub_slugs = run(
        "MATCH (c:Chunk) WHERE c.formId = $fid RETURN DISTINCT c.item AS item, c.subSectionSlug AS slug",
        fid=form_id,
    ).records
    for r in sub_slugs:
        run(
            """
            MATCH (c:Chunk)
            WHERE c.formId = $fid AND c.item = $item AND c.subSectionSlug = $slug
            WITH c ORDER BY c.chunkSeqId ASC
            WITH collect(c) AS nodes
            WHERE size(nodes) > 1
            CALL apoc.nodes.link(nodes, "NEXT", {avoidDuplicates: true})
            RETURN size(nodes)
            """,
            fid=form_id, item=r["item"], slug=r["slug"],
        )

    print("  Step 1 done.")
    return form_id, obj


# ============================================================
# STEP 2: Form / Section / SubSection + parallel LLM summaries
# ============================================================
def _summarise(prompt):
    """Single LLM call — designed to run in a thread."""
    return chat_api.invoke(prompt).content


def step_2_hierarchy(file_path, form_id, obj, workers=LLM_WORKERS, form_type="10-K"):
    print("\n=== STEP 2: Hierarchy + Summaries ===")
    cfg = FORM_TYPE_CONFIG[form_type]
    section_titles = cfg["section_titles"]
    items_to_process = list(section_titles.keys())
    splitter_form = RecursiveCharacterTextSplitter(chunk_size=40000, chunk_overlap=0, length_function=len)
    splitter_section = RecursiveCharacterTextSplitter(chunk_size=60000, chunk_overlap=0, length_function=len)
    splitter_sub = RecursiveCharacterTextSplitter(chunk_size=40000, chunk_overlap=0, length_function=len)

    dims = len(embeddings_api.embed_query("test"))

    # --- Constraints + Qdrant collections ---
    run("CREATE CONSTRAINT unique_form IF NOT EXISTS FOR (n:Form) REQUIRE n.formId IS UNIQUE")
    run("CREATE CONSTRAINT unique_section IF NOT EXISTS FOR (s:Section) REQUIRE s.sectionId IS UNIQUE")
    run("CREATE CONSTRAINT unique_subsection IF NOT EXISTS FOR (ss:SubSection) REQUIRE ss.subSectionId IS UNIQUE")
    for coll_name in ["forms", "sections", "subsections"]:
        if not qdrant.collection_exists(coll_name):
            qdrant.create_collection(
                collection_name=coll_name,
                vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
            )

    # --- Build full text for form summary ---
    section_texts = "\n".join(obj.get(k, "") for k in items_to_process)
    full_text = f"About {obj['names']}...\n{section_texts}"

    form_info = {
        "formId": form_id,
        "formType": form_type,
        "names": obj["names"],
        "cik": obj["cik"],
        "cusip6": obj["cusip6"],
        "source": obj["source"],
        "fiscalYear": obj.get("fiscalYear"),
        "fiscalYearEnd": obj.get("fiscalYearEnd", ""),
        "fiscalQuarter": obj.get("fiscalQuarter", ""),
        "periodOfReport": obj.get("periodOfReport", ""),
        "filingDate": obj.get("filingDate", ""),
    }

    # Create Form node
    run(
        """
        MERGE (f:Form {formId: $fi.formId})
            ON CREATE SET f.names = $fi.names, f.source = $fi.source,
                f.cik = $fi.cik, f.cusip6 = $fi.cusip6,
                f.fiscalYear = $fi.fiscalYear, f.fiscalYearEnd = $fi.fiscalYearEnd,
                f.fiscalQuarter = $fi.fiscalQuarter, f.periodOfReport = $fi.periodOfReport,
                f.filingDate = $fi.filingDate, f.formType = $fi.formType
            ON MATCH SET f.formType = coalesce(f.formType, $fi.formType)
        """,
        fi=form_info,
    )

    # Collect all section + subsection info and LLM prompts
    section_infos = []
    subsection_infos = []

    for item_key in items_to_process:
        item_text = obj.get(item_key, "")
        section_id = f"{form_id}-{item_key}"
        sec = {
            "sectionId": section_id,
            "formId": form_id,
            "item": item_key,
            "title": section_titles.get(item_key, item_key),
            "names": obj["names"],
            "cik": obj["cik"],
            "cusip6": obj["cusip6"],
            "source": obj["source"],
            "fullText": item_text,
        }
        run(
            """
            MERGE (s:Section {sectionId: $sp.sectionId})
                ON CREATE SET s.formId = $sp.formId, s.item = $sp.item,
                    s.title = $sp.title, s.names = $sp.names,
                    s.cik = $sp.cik, s.cusip6 = $sp.cusip6, s.source = $sp.source
            """,
            sp=sec,
        )
        if item_text.strip():
            section_infos.append(sec)

        if not item_text.strip():
            continue
        for sub_title, sub_text in detect_subsections(item_text):
            if not sub_text.strip():
                continue
            slug = slugify(sub_title) if sub_title != "_intro" else "intro"
            sub = {
                "subSectionId": f"{form_id}-{item_key}-{slug}",
                "formId": form_id,
                "item": item_key,
                "title": sub_title if sub_title != "_intro" else f"{section_titles.get(item_key, item_key)} (Introduction)",
                "slug": slug,
                "names": obj["names"],
                "cik": obj["cik"],
                "cusip6": obj["cusip6"],
                "source": obj["source"],
                "fullText": sub_text,
            }
            run(
                """
                MERGE (ss:SubSection {subSectionId: $sp.subSectionId})
                    ON CREATE SET ss.formId = $sp.formId, ss.item = $sp.item,
                        ss.title = $sp.title, ss.slug = $sp.slug,
                        ss.names = $sp.names, ss.cik = $sp.cik,
                        ss.cusip6 = $sp.cusip6, ss.source = $sp.source
                """,
                sp=sub,
            )
            subsection_infos.append(sub)

    print(f"  Created 1 Form, {len(section_infos)} Sections, {len(subsection_infos)} SubSections")

    # --- Parallel LLM summaries ---
    # Build all prompts: (target_type, index, prompt_text)
    tasks = []

    # Form summary
    for part in splitter_form.split_text(full_text):
        tasks.append(("form", 0, (
            f"Write a single, very brief sentence summary of {obj['names'][0]}'s business"
            f" based on the following information...\n {part}"
        )))

    # Section summaries
    for idx, sec in enumerate(section_infos):
        for part in splitter_section.split_text(sec["fullText"]):
            tasks.append(("section", idx, (
                f"Write a concise 2-3 sentence summary of the "
                f"'{sec['title']}' section of "
                f"{sec['names'][0]}'s 10-K filing "
                f"based on the following information...\n{part}"
            )))

    # SubSection summaries
    for idx, sub in enumerate(subsection_infos):
        if len(sub["fullText"]) < 50:
            continue
        for part in splitter_sub.split_text(sub["fullText"]):
            tasks.append(("subsection", idx, (
                f"Write a concise 1-2 sentence summary of the "
                f"'{sub['title']}' sub-section of "
                f"{sub['names'][0]}'s 10-K filing "
                f"based on the following information...\n{part}"
            )))

    print(f"  Dispatching {len(tasks)} LLM summary calls across {workers} threads...")

    # results keyed by (type, idx) -> list of partial summaries
    results = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {}
        for ttype, idx, prompt in tasks:
            f = pool.submit(_summarise, prompt)
            future_map[f] = (ttype, idx)

        done = 0
        for f in as_completed(future_map):
            key = future_map[f]
            results.setdefault(key, []).append(f.result())
            done += 1
            if done % 10 == 0:
                print(f"    {done}/{len(tasks)} summaries done")

    print(f"  All {len(tasks)} summaries complete")

    # --- Write summaries to Neo4j + embeddings to Qdrant ---
    # Form
    form_summary = "\n\n".join(results.get(("form", 0), [""]))
    form_emb = embeddings_api.embed_query(form_summary)
    run("MATCH (f:Form {formId: $fid}) SET f.summary = $summary", fid=form_id, summary=form_summary)

    try:
        form_offset = qdrant.get_collection("forms").points_count
    except Exception:
        form_offset = 0
    qdrant.upsert(collection_name="forms", points=[PointStruct(
        id=form_offset, vector=form_emb,
        payload={
            "formId": form_id,
            "formType": form_type,
            "fiscalYear": obj.get("fiscalYear"),
            "fiscalQuarter": obj.get("fiscalQuarter", ""),
            "cik": obj.get("cik", ""),
            "cusip6": obj.get("cusip6", ""),
        },
    )])

    # Sections — batch embed
    sec_summaries = []
    sec_ids = []
    sec_infos_for_qdrant = []
    for idx, sec in enumerate(section_infos):
        s = "\n\n".join(results.get(("section", idx), [""]))
        sec_summaries.append(s)
        sec_ids.append(sec["sectionId"])
        sec_infos_for_qdrant.append(sec)

    if sec_summaries:
        sec_embs = embeddings_api.embed_documents(sec_summaries)
        for sid, s in zip(sec_ids, sec_summaries):
            run("MATCH (s:Section {sectionId: $sid}) SET s.summary = $summary", sid=sid, summary=s)

        try:
            sec_offset = qdrant.get_collection("sections").points_count
        except Exception:
            sec_offset = 0
        sec_points = [
            PointStruct(
                id=sec_offset + i, vector=emb,
                payload={
                    "sectionId": sid,
                    "formId": sec_infos_for_qdrant[i]["formId"],
                    "item": sec_infos_for_qdrant[i]["item"],
                    "title": sec_infos_for_qdrant[i]["title"],
                },
            )
            for i, (sid, emb) in enumerate(zip(sec_ids, sec_embs))
        ]
        qdrant.upsert(collection_name="sections", points=sec_points)
        print(f"  Wrote {len(sec_points)} section summaries + embeddings to Qdrant")

    # SubSections — batch embed
    sub_summaries = []
    sub_ids = []
    sub_infos_for_qdrant = []
    for idx, sub in enumerate(subsection_infos):
        s = "\n\n".join(results.get(("subsection", idx), [""]))
        if not s.strip():
            continue
        sub_summaries.append(s)
        sub_ids.append(sub["subSectionId"])
        sub_infos_for_qdrant.append(sub)

    if sub_summaries:
        try:
            sub_offset = qdrant.get_collection("subsections").points_count
        except Exception:
            sub_offset = 0

        for i in range(0, len(sub_summaries), EMBED_BATCH):
            batch_s = sub_summaries[i : i + EMBED_BATCH]
            batch_ids = sub_ids[i : i + EMBED_BATCH]
            batch_infos = sub_infos_for_qdrant[i : i + EMBED_BATCH]
            embs = embeddings_api.embed_documents(batch_s)
            for sid, s in zip(batch_ids, batch_s):
                run("MATCH (ss:SubSection {subSectionId: $sid}) SET ss.summary = $s", sid=sid, s=s)
            sub_points = [
                PointStruct(
                    id=sub_offset + i + j, vector=emb,
                    payload={
                        "subSectionId": sid,
                        "formId": info["formId"],
                        "item": info["item"],
                        "title": info["title"],
                        "slug": info["slug"],
                    },
                )
                for j, (sid, emb, info) in enumerate(zip(batch_ids, embs, batch_infos))
            ]
            qdrant.upsert(collection_name="subsections", points=sub_points)
        print(f"  Wrote {len(sub_summaries)} subsection summaries + embeddings to Qdrant")

    # --- Relationships ---
    print("  Creating relationships...")
    run("MATCH (f:Form {formId:$fid}), (s:Section {formId:$fid}) MERGE (f)-[:HAS_SECTION]->(s)", fid=form_id)
    run("MATCH (s:Section {formId:$fid}), (ss:SubSection {formId:$fid}) WHERE s.item = ss.item MERGE (s)-[:HAS_SUBSECTION]->(ss)", fid=form_id)
    run("MATCH (ss:SubSection {formId:$fid}), (c:Chunk {formId:$fid}) WHERE ss.item = c.item AND ss.slug = c.subSectionSlug MERGE (ss)-[:HAS_CHUNK]->(c)", fid=form_id)
    run("MATCH (ss:SubSection {formId:$fid}), (c:Chunk {formId:$fid}) WHERE ss.item = c.item AND ss.slug = c.subSectionSlug AND c.chunkSeqId = 0 MERGE (ss)-[:FIRST_CHUNK]->(c)", fid=form_id)
    run("MATCH (c:Chunk {formId:$fid}), (f:Form {formId:$fid}) MERGE (c)-[:PART_OF]->(f)", fid=form_id)

    # NEXT_FILING chain
    run(
        """
        MATCH (f:Form)
        WHERE f.cik = $cik AND f.formType = $formType AND f.fiscalYear IS NOT NULL
        WITH f ORDER BY f.fiscalYear ASC, coalesce(f.periodOfReport,'') ASC
        WITH collect(f) AS forms
        WHERE size(forms) > 1
        CALL apoc.nodes.link(forms, "NEXT_FILING", {avoidDuplicates: true})
        RETURN size(forms)
        """,
        cik=obj["cik"],
        formType=form_type,
    )

    print("  Step 2 done.")


# ============================================================
# STEP 3: Company node + FILED
# ============================================================
def step_3_company(obj, form_id):
    print("\n=== STEP 3: Company + FILED ===")
    import csv

    run("CREATE CONSTRAINT unique_company IF NOT EXISTS FOR (n:Company) REQUIRE n.cusip6 IS UNIQUE")

    run(
        """
        MERGE (c:Company {cusip6: $cusip6})
            ON CREATE SET c.name = $name, c.names = $names, c.cik = $cik
            ON MATCH  SET c.names = coalesce(c.names, $names), c.name = coalesce(c.name, $name)
        WITH c
        MATCH (f:Form {formId: $fid})
        MERGE (c)-[:FILED]->(f)
        """,
        cusip6=obj["cusip6"], name=obj["names"][0], names=obj["names"],
        cik=obj["cik"], fid=form_id,
    )

    # Link to Country node (US) if it exists
    run(
        """
        MATCH (c:Company {cusip6: $cusip6}), (co:Country {code: 'US'})
        MERGE (c)-[:INCORPORATED_IN]->(co)
        """,
        cusip6=obj["cusip6"],
    )

    # Load form13.csv if it has data
    json_matches = (
        glob.glob(os.path.join(ROOT_DIR, "data", "*", "form10k", f"{form_id}.json"))
        or glob.glob(os.path.join(ROOT_DIR, "data", "*", "form10q", f"{form_id}.json"))
    )
    csv_path = os.path.join(os.path.dirname(os.path.dirname(json_matches[0])), "form13.csv") if json_matches else ""
    if os.path.exists(csv_path):
        with open(csv_path) as f:
            rows = list(csv.DictReader(f))
        if rows:
            print(f"  Loading {len(rows)} Form 13 records")
            run("CREATE CONSTRAINT unique_manager IF NOT EXISTS FOR (n:Manager) REQUIRE n.cik IS UNIQUE")
            for row in rows:
                run(
                    "MERGE (mgr:Manager {cik: $m.managerCik}) ON CREATE SET mgr.name = $m.managerName, mgr.address = $m.managerAddress",
                    m=row,
                )
                run(
                    """
                    MATCH (mgr:Manager {cik: $m.managerCik}), (com:Company {cusip6: $m.cusip6})
                    MERGE (mgr)-[o:OWNS_STOCK_IN {reportCalendarOrQuarter: $m.reportCalendarOrQuarter}]->(com)
                        ON CREATE SET o.value = toFloat($m.value), o.shares = toInteger($m.shares)
                    """,
                    m=row,
                )
        else:
            print("  form13.csv is empty, skipping managers")
    else:
        print("  No form13.csv found, skipping managers")

    print("  Step 3 done.")


# ============================================================
# MAIN
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="Fast single-company ingestion (10-K or 10-Q)")
    parser.add_argument("--company-dir", required=True, help="Company data dir relative to script (e.g. data/costco)")
    parser.add_argument("--form-type", choices=["10-K", "10-Q"], help="Filing type (auto-detected if omitted)")
    parser.add_argument("--workers", type=int, default=LLM_WORKERS, help="Parallel LLM workers (default 8)")
    args = parser.parse_args()

    llm_workers = args.workers

    company_path = os.path.join(ROOT_DIR, args.company_dir)

    # Auto-detect form type or use specified
    if args.form_type:
        form_types = [args.form_type]
    else:
        form_types = []
        for ft, cfg in FORM_TYPE_CONFIG.items():
            if glob.glob(os.path.join(company_path, cfg["json_glob"])):
                form_types.append(ft)
        if not form_types:
            print(f"ERROR: No form10k/ or form10q/ JSON files found in {company_path}/")
            return

    import time
    t0 = time.time()

    for form_type in form_types:
        cfg = FORM_TYPE_CONFIG[form_type]
        json_files = glob.glob(os.path.join(company_path, cfg["json_glob"]))
        if not json_files:
            print(f"No {form_type} files found, skipping.")
            continue

        for jf in json_files:
            print(f"\n{'='*60}")
            print(f"Ingesting ({form_type}): {os.path.basename(jf)}")
            print(f"{'='*60}")
            form_id, obj = step_1_chunks(jf, form_type=form_type)
            step_2_hierarchy(jf, form_id, obj, workers=llm_workers, form_type=form_type)
            step_3_company(obj, form_id)

    elapsed = time.time() - t0
    print(f"\n{'='*60}")
    print(f"DONE in {elapsed:.1f}s")
    print(f"{'='*60}")

    # Quick verification
    for label in ["Form", "Section", "SubSection", "Chunk", "Company"]:
        cnt = run(f"MATCH (n:{label}) RETURN count(n) AS c").records[0]["c"]
        print(f"  {label}: {cnt}")

    _driver.close()


if __name__ == "__main__":
    main()

"""
Combined Knowledge Graph Construction Script
Runs all KG-building steps from notebooks 0-3, skipping LangChain demo QA cells.
"""

import os
import sys
import json
import csv
import glob
import re
import textwrap

from dotenv import load_dotenv
from neo4j import GraphDatabase
from langchain_openai import OpenAIEmbeddings, ChatOpenAI
from langchain_text_splitters import RecursiveCharacterTextSplitter
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

# ============================================================
# SHARED CONFIG (from shared.ipynb)
# ============================================================
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
DATA_DIR = os.path.join(ROOT_DIR, os.getenv("DATA_DIR") or "data/single")

VECTOR_INDEX_NAME = "form_10k_chunks"
VECTOR_NODE_LABEL = "Chunk"
VECTOR_SOURCE_PROPERTY = "text"
VECTOR_EMBEDDING_PROPERTY = "textEmbedding"

embeddings_api = OpenAIEmbeddings(api_key=OPENAI_API_KEY)
chat_api = ChatOpenAI()
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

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
ITEMS_TO_PROCESS = list(SECTION_TITLES.keys())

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

SECTION_TITLES_TRANSCRIPT = {
    "prepared_remarks": "Prepared Remarks",
    "qa": "Q&A",
}

# Page header/footer patterns per form type
_PAGE_HEADER_RE_10K = re.compile(r"^.{0,40}\|\s*\d{4}\s+Form\s+10-K\s*\|\s*\d+$", re.IGNORECASE)
_PAGE_HEADER_RE_10Q = re.compile(r"^.{0,40}\|\s*Q\d\s*\d{4}\s+Form\s+10-Q\s*\|\s*\d+$", re.IGNORECASE)
_PAGE_HEADER_RE_NONE = re.compile(r"^\Z")  # matches nothing; transcripts have no page headers
_PAGE_HEADER_RE = _PAGE_HEADER_RE_10K  # default for shared helpers

FORM_TYPE_CONFIG = {
    "10-K": {
        "section_titles": SECTION_TITLES,
        "json_glob": "form10k/*.json",
        "page_header_re": _PAGE_HEADER_RE_10K,
    },
    "10-Q": {
        "section_titles": SECTION_TITLES_10Q,
        "json_glob": "form10q/*.json",
        "page_header_re": _PAGE_HEADER_RE_10Q,
    },
    "Transcript": {
        "section_titles": SECTION_TITLES_TRANSCRIPT,
        "json_glob": "transcript/*.json",
        "page_header_re": _PAGE_HEADER_RE_NONE,
    },
}


def slugify(text):
    """Convert a heading like 'Company Background' to 'company-background'."""
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"[\s-]+", "-", text)
    return text.strip("-")[:60]


def detect_subsections(section_text):
    """Split section text into sub-sections based on sub-headings.

    Returns a list of (title, content) tuples.
    The first element may have title='_intro' for text before any sub-heading.
    """
    if not section_text or not section_text.strip():
        return [("_intro", section_text or "")]

    lines = section_text.split("\n")
    subsections = []
    current_title = "_intro"
    current_lines = []

    for i, line in enumerate(lines):
        stripped = line.strip()

        # Skip empty lines for heading detection (but keep them in content)
        if not stripped:
            current_lines.append(line)
            continue

        # Skip page headers
        if _PAGE_HEADER_RE.match(stripped):
            continue

        # Detect sub-headings: short line, starts with uppercase, no trailing
        # sentence punctuation, not a table row (no $ or multiple digits)
        is_heading = (
            len(stripped) < 80
            and stripped[0].isupper()
            and not stripped.endswith((".", ",", ";", ":", "%"))
            and not re.search(r"\$\s*[\d,]+", stripped)
            and not re.match(r"^(Item\s+\d|Part\s+[IV])", stripped, re.IGNORECASE)
            and not re.match(r"^[\d\.\,\$\%\s]+$", stripped)  # pure numbers
            and len(stripped.split()) <= 12
        )

        if is_heading:
            # Check context: next non-empty line should be substantial content
            has_content_after = False
            for j in range(i + 1, min(i + 5, len(lines))):
                next_stripped = lines[j].strip()
                if next_stripped and not _PAGE_HEADER_RE.match(next_stripped):
                    has_content_after = len(next_stripped) >= 40
                    break

            if has_content_after:
                # Save previous sub-section
                text = "\n".join(current_lines).strip()
                if text or current_title != "_intro":
                    subsections.append((current_title, text))
                current_title = stripped
                current_lines = []
                continue

        current_lines.append(line)

    # Save last sub-section
    text = "\n".join(current_lines).strip()
    if text or current_title != "_intro":
        subsections.append((current_title, text))

    # If we only got _intro, return it as-is
    if len(subsections) == 1 and subsections[0][0] == "_intro":
        return subsections

    # Merge _intro into first real sub-section if _intro is very short
    if subsections and subsections[0][0] == "_intro" and len(subsections[0][1]) < 100:
        if len(subsections) > 1:
            merged_text = (subsections[0][1] + "\n\n" + subsections[1][1]).strip()
            subsections[1] = (subsections[1][0], merged_text)
            subsections.pop(0)

    return subsections


_driver = GraphDatabase.driver(uri=NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))


class _DbProxy:
    """Wrapper that always passes database_ to execute_query."""
    def execute_query(self, query, *, database_=None, **kwargs):
        return _driver.execute_query(query, database_=database_ or NEO4J_DATABASE, **kwargs)
    def close(self):
        _driver.close()

gdb = _DbProxy()

print(f"Connecting to Neo4j at {NEO4J_URI} as {NEO4J_USERNAME}")
print(f"Using data from {DATA_DIR}")
print(f"Database: {NEO4J_DATABASE}")

# ============================================================
# STEP 0: RESET (from 0-reset.ipynb)
# ============================================================
def step_0_reset():
    print("\n" + "=" * 60)
    print("STEP 0: Resetting database...")
    print("=" * 60)

    result = gdb.execute_query("RETURN 'Hello, World!' AS message")
    print(f"Connection test: {result.records[0].get('message')}")

    for constraint in gdb.execute_query("SHOW CONSTRAINTS").records:
        print(f"  Removing constraint {constraint['name']}")
        gdb.execute_query(f"DROP CONSTRAINT {constraint['name']}")

    for index in gdb.execute_query("SHOW INDEXES").records:
        print(f"  Removing index {index['name']}")
        gdb.execute_query(f"DROP INDEX `{index['name']}`")

    gdb.execute_query("MATCH (all) DETACH DELETE all")
    print("Database reset complete.")


# ============================================================
# STEP 1: MINIMUM VIABLE GRAPH (from 1-mvg.ipynb)
# ============================================================
def step_1_mvg(form_type="10-K"):
    cfg = FORM_TYPE_CONFIG[form_type]
    items_to_process = list(cfg["section_titles"].keys())
    json_glob = cfg["json_glob"]

    print("\n" + "=" * 60)
    print(f"STEP 1: Building Minimum Viable Graph (formType={form_type})...")
    print("=" * 60)

    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=2000, chunk_overlap=200, length_function=len, is_separator_regex=False,
    )

    def split_form10k_data_from_file(file):
        chunks_with_metadata = []
        file_as_object = json.load(open(file))
        # Prefer explicit formId (10-Q JSON), else derive from filename (10-K)
        form_id = file_as_object.get("formId") or file[file.rindex("/") + 1 : file.rindex(".")]
        for item in items_to_process:
            item_text = file_as_object.get(item, "")
            if not item_text.strip():
                print(f"  Skipping {item} (empty)")
                continue
            print(f"  Processing {item} from {os.path.basename(file)}")
            subsections = detect_subsections(item_text)
            total_chunks = 0
            for sub_title, sub_text in subsections:
                if not sub_text.strip():
                    continue
                sub_slug = slugify(sub_title) if sub_title != "_intro" else "intro"
                sub_chunks = text_splitter.split_text(sub_text)
                for seq_id, chunk_text in enumerate(sub_chunks[:20]):
                    chunks_with_metadata.append(
                        {
                            "text": chunk_text,
                            "item": item,
                            "subSection": sub_title,
                            "subSectionSlug": sub_slug,
                            "chunkSeqId": seq_id,
                            "formId": form_id,
                            "chunkId": f"{form_id}-{item}-{sub_slug}-chunk{seq_id:04d}",
                            "names": file_as_object["names"],
                            "cik": file_as_object["cik"],
                            "cusip6": file_as_object["cusip6"],
                            "source": file_as_object["source"],
                        }
                    )
                    total_chunks += 1
                print(f"    {sub_slug}: {len(sub_chunks)} chunks")
            print(f"    Total: {total_chunks} chunks")
        return chunks_with_metadata

    merge_chunk_node_query = """
    MERGE(mergedChunk:Chunk {chunkId: $chunkParam.chunkId})
        ON CREATE SET
            mergedChunk.names = $chunkParam.names,
            mergedChunk.formId = $chunkParam.formId,
            mergedChunk.cik = $chunkParam.cik,
            mergedChunk.cusip6 = $chunkParam.cusip6,
            mergedChunk.source = $chunkParam.source,
            mergedChunk.item = $chunkParam.item,
            mergedChunk.subSection = $chunkParam.subSection,
            mergedChunk.subSectionSlug = $chunkParam.subSectionSlug,
            mergedChunk.chunkSeqId = $chunkParam.chunkSeqId,
            mergedChunk.text = $chunkParam.text
    RETURN mergedChunk
    """

    # Create constraint
    gdb.execute_query(
        "CREATE CONSTRAINT unique_chunk IF NOT EXISTS FOR (c:Chunk) REQUIRE c.chunkId IS UNIQUE"
    )

    # Load all filing JSON files for this form type
    all_file_names = glob.glob(f"{DATA_DIR}/*/{json_glob}")
    print(f"Found {len(all_file_names)} {form_type} files")

    for i, file_name in enumerate(all_file_names):
        print(f"\n  === Processing {i + 1} of {len(all_file_names)} ===")
        chunk_list = split_form10k_data_from_file(file_name)
        node_count = 0
        for chunk in chunk_list:
            gdb.execute_query(merge_chunk_node_query, chunkParam=chunk)
            node_count += 1
        print(f"  Created {node_count} Chunk nodes")

    chunk_count = gdb.execute_query("MATCH (n:Chunk) RETURN count(n) as cnt").records[0]["cnt"]
    print(f"\nTotal Chunk nodes: {chunk_count}")

    # Create Qdrant collection for chunks
    text_embedding = embeddings_api.embed_query("test")
    vector_dimensions = len(text_embedding)
    print(f"Vector dimensions: {vector_dimensions}")

    if not qdrant.collection_exists("chunks"):
        qdrant.create_collection(
            collection_name="chunks",
            vectors_config=VectorParams(size=vector_dimensions, distance=Distance.COSINE),
        )
    print("Qdrant collection 'chunks' ready.")

    # Generate embeddings and store in Qdrant
    print("Generating embeddings for all chunks...")
    all_chunks = gdb.execute_query(
        "MATCH (chunk:Chunk) RETURN chunk.text AS text, chunk.chunkId AS chunkId, chunk.formId AS formId, chunk.item AS item, chunk.subSectionSlug AS subSectionSlug, chunk.chunkSeqId AS chunkSeqId"
    ).records
    print(f"  {len(all_chunks)} chunks to embed")

    BATCH = 100
    for i in range(0, len(all_chunks), BATCH):
        batch = all_chunks[i : i + BATCH]
        texts = [c["text"] for c in batch]
        embeddings = embeddings_api.embed_documents(texts)
        points = [
            PointStruct(
                id=i + j,
                vector=emb,
                payload={
                    "chunkId": c["chunkId"],
                    "formId": c["formId"],
                    "item": c["item"],
                    "subSectionSlug": c["subSectionSlug"],
                    "chunkSeqId": c["chunkSeqId"],
                },
            )
            for j, (c, emb) in enumerate(zip(batch, embeddings))
        ]
        qdrant.upsert(collection_name="chunks", points=points)
        print(f"  Embedded {min(i + BATCH, len(all_chunks))}/{len(all_chunks)} chunks")

    print(f"  Done embedding all {len(all_chunks)} chunks to Qdrant.")

    # Create NEXT relationships using APOC
    print("Creating NEXT relationships (linked lists)...")
    distinct_form_ids = [
        r["formId"]
        for r in gdb.execute_query("MATCH (c:Chunk) RETURN DISTINCT c.formId as formId").records
    ]

    cypher = """
    MATCH (c:Chunk)
    WHERE c.formId = $formIdParam
        AND c.item = $itemParam
        AND c.subSectionSlug = $subSlugParam
    WITH c ORDER BY c.chunkSeqId ASC
    WITH collect(c) as chunk_list
    WHERE size(chunk_list) > 1
        CALL apoc.nodes.link(chunk_list, "NEXT", {avoidDuplicates: true})
    RETURN size(chunk_list)
    """

    # Get distinct sub-section slugs per form+item
    sub_slugs = gdb.execute_query(
        "MATCH (c:Chunk) RETURN DISTINCT c.formId AS formId, c.item AS item, c.subSectionSlug AS slug"
    ).records

    for r in sub_slugs:
        gdb.execute_query(cypher, formIdParam=r["formId"], itemParam=r["item"], subSlugParam=r["slug"])

    print("NEXT relationships created.")
    print("Step 1 complete!")


# ============================================================
# STEP 2: EXPAND CONTEXT (from 2-expand-context.ipynb)
# ============================================================
def step_2_expand_context(form_type="10-K"):
    cfg = FORM_TYPE_CONFIG[form_type]
    items_to_process = list(cfg["section_titles"].keys())
    section_titles = cfg["section_titles"]
    json_glob = cfg["json_glob"]

    print("\n" + "=" * 60)
    print(f"STEP 2: Expanding Context (formType={form_type}, Form nodes + summaries)...")
    print("=" * 60)

    def extract_form_from_file(file):
        file_as_object = json.load(open(file))
        form_id = file_as_object.get("formId") or file[file.rindex("/") + 1 : file.rindex(".")]
        section_texts = "\n".join(
            file_as_object.get(item_key, "") for item_key in items_to_process
        )
        full_text = f"About {file_as_object['names']}...\n{section_texts}"
        return {
            "formId": form_id,
            "formType": file_as_object.get("formType", form_type),
            "names": file_as_object["names"],
            "cik": file_as_object["cik"],
            "cusip6": file_as_object["cusip6"],
            "source": file_as_object["source"],
            "fiscalYear": file_as_object.get("fiscalYear"),
            "fiscalYearEnd": file_as_object.get("fiscalYearEnd", ""),
            "fiscalQuarter": file_as_object.get("fiscalQuarter", ""),
            "periodOfReport": file_as_object.get("periodOfReport", ""),
            "filingDate": file_as_object.get("filingDate", ""),
            "fullText": full_text,
        }

    # Create constraint
    gdb.execute_query(
        "CREATE CONSTRAINT unique_form IF NOT EXISTS FOR (n:Form) REQUIRE n.formId IS UNIQUE"
    )

    merge_form_query = """
    MERGE (f:Form {formId: $formInfo.formId})
        ON CREATE
            SET f.names = $formInfo.names,
                f.source = $formInfo.source,
                f.cik = $formInfo.cik,
                f.cusip6 = $formInfo.cusip6,
                f.fiscalYear = $formInfo.fiscalYear,
                f.fiscalYearEnd = $formInfo.fiscalYearEnd,
                f.fiscalQuarter = $formInfo.fiscalQuarter,
                f.periodOfReport = $formInfo.periodOfReport,
                f.filingDate = $formInfo.filingDate,
                f.formType = $formInfo.formType
        ON MATCH
            SET f.formType = coalesce(f.formType, $formInfo.formType),
                f.fiscalQuarter = coalesce(f.fiscalQuarter, $formInfo.fiscalQuarter),
                f.periodOfReport = coalesce(f.periodOfReport, $formInfo.periodOfReport)
    RETURN f.formId
    """

    # Create Form nodes
    all_file_names = glob.glob(f"{DATA_DIR}/*/{json_glob}")
    all_forms = []

    for i, file_name in enumerate(all_file_names):
        print(f"  Creating Form node {i + 1}/{len(all_file_names)}")
        form = extract_form_from_file(file_name)
        all_forms.append(form)
        gdb.execute_query(merge_form_query, formInfo=form)

    form_count = gdb.execute_query("MATCH (n:Form) RETURN count(n) as cnt").records[0]["cnt"]
    print(f"Total Form nodes: {form_count}")

    # --- Section nodes ---
    print("\nCreating Section nodes...")
    gdb.execute_query(
        "CREATE CONSTRAINT unique_section IF NOT EXISTS FOR (s:Section) REQUIRE s.sectionId IS UNIQUE"
    )

    merge_section_query = """
    MERGE (s:Section {sectionId: $sp.sectionId})
        ON CREATE SET
            s.formId = $sp.formId,
            s.item   = $sp.item,
            s.title  = $sp.title,
            s.names  = $sp.names,
            s.cik    = $sp.cik,
            s.cusip6 = $sp.cusip6,
            s.source = $sp.source
    RETURN s.sectionId
    """

    all_sections = []

    for file_name in all_file_names:
        file_as_object = json.load(open(file_name))
        form_id = file_as_object.get("formId") or file_name[file_name.rindex("/") + 1 : file_name.rindex(".")]
        for item_key in items_to_process:
            item_text = file_as_object.get(item_key, "")
            section_info = {
                "sectionId": f"{form_id}-{item_key}",
                "formId": form_id,
                "item": item_key,
                "title": section_titles.get(item_key, item_key),
                "names": file_as_object["names"],
                "cik": file_as_object["cik"],
                "cusip6": file_as_object["cusip6"],
                "source": file_as_object["source"],
                "fullText": item_text,
            }
            gdb.execute_query(merge_section_query, sp=section_info)
            if item_text.strip():
                all_sections.append(section_info)

    section_count = gdb.execute_query("MATCH (s:Section) RETURN count(s) as cnt").records[0]["cnt"]
    print(f"  Section nodes: {section_count}")

    # --- SubSection nodes ---
    print("\nCreating SubSection nodes...")
    gdb.execute_query(
        "CREATE CONSTRAINT unique_subsection IF NOT EXISTS FOR (ss:SubSection) REQUIRE ss.subSectionId IS UNIQUE"
    )

    merge_subsection_query = """
    MERGE (ss:SubSection {subSectionId: $sp.subSectionId})
        ON CREATE SET
            ss.formId = $sp.formId,
            ss.item   = $sp.item,
            ss.title  = $sp.title,
            ss.slug   = $sp.slug,
            ss.names  = $sp.names,
            ss.cik    = $sp.cik,
            ss.cusip6 = $sp.cusip6,
            ss.source = $sp.source
    RETURN ss.subSectionId
    """

    all_subsections = []

    for file_name in all_file_names:
        file_as_object = json.load(open(file_name))
        form_id = file_as_object.get("formId") or file_name[file_name.rindex("/") + 1 : file_name.rindex(".")]
        for item_key in items_to_process:
            item_text = file_as_object.get(item_key, "")
            if not item_text.strip():
                continue
            subsections = detect_subsections(item_text)
            for sub_title, sub_text in subsections:
                if not sub_text.strip():
                    continue
                sub_slug = slugify(sub_title) if sub_title != "_intro" else "intro"
                sub_info = {
                    "subSectionId": f"{form_id}-{item_key}-{sub_slug}",
                    "formId": form_id,
                    "item": item_key,
                    "title": sub_title if sub_title != "_intro" else f"{section_titles.get(item_key, item_key)} (Introduction)",
                    "slug": sub_slug,
                    "names": file_as_object["names"],
                    "cik": file_as_object["cik"],
                    "cusip6": file_as_object["cusip6"],
                    "source": file_as_object["source"],
                    "fullText": sub_text,
                }
                gdb.execute_query(merge_subsection_query, sp=sub_info)
                all_subsections.append(sub_info)

    subsection_count = gdb.execute_query("MATCH (ss:SubSection) RETURN count(ss) as cnt").records[0]["cnt"]
    print(f"  SubSection nodes: {subsection_count}")

    # Create Qdrant collection for forms
    text_embedding = embeddings_api.embed_query("test")
    vector_dimensions = len(text_embedding)

    if not qdrant.collection_exists("forms"):
        qdrant.create_collection(
            collection_name="forms",
            vectors_config=VectorParams(size=vector_dimensions, distance=Distance.COSINE),
        )
    print("Qdrant collection 'forms' ready.")

    # Generate summaries and embeddings
    print("Generating summaries for each form (LLM calls)...")
    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=40000, chunk_overlap=0, length_function=len, is_separator_regex=False,
    )

    form_points = []
    for idx, form_info in enumerate(all_forms):
        split_text = text_splitter.split_text(form_info["fullText"])
        summary = ""
        for partial_text in split_text:
            partial_summary = chat_api.invoke(
                f"Write a single, very brief sentence summary of {form_info['names'][0]}'s business"
                f" based on the following information...\n {partial_text}"
            )
            summary += partial_summary.content + "\n\n"
        print(f"  Summarized {form_info['names'][0]} ({len(summary)} chars)")
        form_info["summary"] = summary
        emb = embeddings_api.embed_query(summary)

        gdb.execute_query(
            "MATCH (f:Form {formId: $fid}) SET f.summary = $summary",
            fid=form_info["formId"], summary=summary,
        )
        form_points.append(PointStruct(
            id=idx, vector=emb,
            payload={
                "formId": form_info["formId"],
                "formType": form_info.get("formType", ""),
                "fiscalYear": form_info.get("fiscalYear"),
                "fiscalQuarter": form_info.get("fiscalQuarter", ""),
                "cik": form_info.get("cik", ""),
                "cusip6": form_info.get("cusip6", ""),
            },
        ))

    if form_points:
        qdrant.upsert(collection_name="forms", points=form_points)
    print(f"  Uploaded {len(form_points)} form embeddings to Qdrant.")

    # --- Section summaries + embeddings (Qdrant) ---
    if not qdrant.collection_exists("sections"):
        qdrant.create_collection(
            collection_name="sections",
            vectors_config=VectorParams(size=vector_dimensions, distance=Distance.COSINE),
        )
    print("Qdrant collection 'sections' ready.")

    print("Generating Section summaries (LLM calls)...")
    section_text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=60000, chunk_overlap=0, length_function=len, is_separator_regex=False,
    )

    section_points = []
    for idx, section_info in enumerate(all_sections):
        split_text = section_text_splitter.split_text(section_info["fullText"])
        summary = ""
        for partial_text in split_text:
            partial_summary = chat_api.invoke(
                f"Write a concise 2-3 sentence summary of the "
                f"'{section_info['title']}' section of "
                f"{section_info['names'][0]}'s {form_type} filing "
                f"based on the following information...\n{partial_text}"
            )
            summary += partial_summary.content + "\n\n"
        print(f"  Summarized {section_info['names'][0]} / {section_info['title']} ({len(summary)} chars)")
        section_info["summary"] = summary
        emb = embeddings_api.embed_query(summary)

        gdb.execute_query(
            "MATCH (s:Section {sectionId: $sid}) SET s.summary = $summary",
            sid=section_info["sectionId"], summary=summary,
        )
        section_points.append(PointStruct(
            id=idx, vector=emb,
            payload={
                "sectionId": section_info["sectionId"],
                "formId": section_info["formId"],
                "item": section_info["item"],
                "title": section_info["title"],
            },
        ))

    if section_points:
        qdrant.upsert(collection_name="sections", points=section_points)
    print(f"  Uploaded {len(section_points)} section embeddings to Qdrant.")

    # --- SubSection summaries + embeddings (Qdrant) ---
    if not qdrant.collection_exists("subsections"):
        qdrant.create_collection(
            collection_name="subsections",
            vectors_config=VectorParams(size=vector_dimensions, distance=Distance.COSINE),
        )
    print("Qdrant collection 'subsections' ready.")

    print("Generating SubSection summaries (LLM calls)...")
    subsection_text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=40000, chunk_overlap=0, length_function=len, is_separator_regex=False,
    )

    subsection_points = []
    for sub_info in all_subsections:
        if len(sub_info["fullText"]) < 50:
            continue
        split_text = subsection_text_splitter.split_text(sub_info["fullText"])
        summary = ""
        for partial_text in split_text:
            partial_summary = chat_api.invoke(
                f"Write a concise 1-2 sentence summary of the "
                f"'{sub_info['title']}' sub-section of "
                f"{sub_info['names'][0]}'s {form_type} filing "
                f"based on the following information...\n{partial_text}"
            )
            summary += partial_summary.content + "\n\n"
        print(f"  Summarized {sub_info['item']}/{sub_info['slug']} ({len(summary)} chars)")
        sub_info["summary"] = summary
        emb = embeddings_api.embed_query(summary)

        gdb.execute_query(
            "MATCH (ss:SubSection {subSectionId: $sid}) SET ss.summary = $summary",
            sid=sub_info["subSectionId"], summary=summary,
        )
        subsection_points.append(PointStruct(
            id=len(subsection_points), vector=emb,
            payload={
                "subSectionId": sub_info["subSectionId"],
                "formId": sub_info["formId"],
                "item": sub_info["item"],
                "title": sub_info["title"],
                "slug": sub_info["slug"],
            },
        ))

    if subsection_points:
        for i in range(0, len(subsection_points), 100):
            qdrant.upsert(collection_name="subsections", points=subsection_points[i:i+100])
    print(f"  Uploaded {len(subsection_points)} subsection embeddings to Qdrant.")

    # --- Relationships ---

    # HAS_SECTION: Form -> Section
    print("Creating HAS_SECTION relationships...")
    result = gdb.execute_query(
        """
        MATCH (f:Form), (s:Section)
        WHERE f.formId = s.formId
        MERGE (f)-[r:HAS_SECTION]->(s)
        RETURN count(r)
        """
    ).records
    print(f"  HAS_SECTION relationships: {result[0][0]}")

    # HAS_SUBSECTION: Section -> SubSection
    print("Creating HAS_SUBSECTION relationships...")
    result = gdb.execute_query(
        """
        MATCH (s:Section), (ss:SubSection)
        WHERE s.formId = ss.formId AND s.item = ss.item
        MERGE (s)-[r:HAS_SUBSECTION]->(ss)
        RETURN count(r)
        """
    ).records
    print(f"  HAS_SUBSECTION relationships: {result[0][0]}")

    # HAS_CHUNK: SubSection -> Chunk
    print("Creating HAS_CHUNK relationships...")
    result = gdb.execute_query(
        """
        MATCH (ss:SubSection), (c:Chunk)
        WHERE ss.formId = c.formId AND ss.item = c.item AND ss.slug = c.subSectionSlug
        MERGE (ss)-[r:HAS_CHUNK]->(c)
        RETURN count(r)
        """
    ).records
    print(f"  HAS_CHUNK relationships: {result[0][0]}")

    # FIRST_CHUNK: SubSection -> first Chunk
    print("Creating FIRST_CHUNK relationships...")
    result = gdb.execute_query(
        """
        MATCH (ss:SubSection), (c:Chunk)
        WHERE ss.formId = c.formId AND ss.item = c.item AND ss.slug = c.subSectionSlug AND c.chunkSeqId = 0
        MERGE (ss)-[r:FIRST_CHUNK]->(c)
        RETURN count(r)
        """
    ).records
    print(f"  FIRST_CHUNK relationships: {result[0][0]}")

    # PART_OF: Chunk -> Form (kept for backward compatibility)
    print("Creating PART_OF relationships...")
    result = gdb.execute_query(
        """
        MATCH (c:Chunk), (f:Form)
        WHERE c.formId = f.formId
        MERGE (c)-[r:PART_OF]->(f)
        RETURN count(r)
        """
    ).records
    print(f"  PART_OF relationships: {result[0][0]}")

    # NEXT_FILING: chronological chain between filings of the same company AND formType
    print("Creating NEXT_FILING relationships...")
    result = gdb.execute_query(
        """
        MATCH (f:Form)
        WHERE f.fiscalYear IS NOT NULL
        WITH f
          ORDER BY f.fiscalYear ASC,
                   coalesce(f.fiscalQuarter, '') ASC,
                   coalesce(f.periodOfReport, '') ASC
        WITH f.cik AS cik, coalesce(f.formType, '10-K') AS formType, collect(f) AS forms
        WHERE size(forms) > 1
        CALL apoc.nodes.link(forms, "NEXT_FILING", {avoidDuplicates: true})
        RETURN cik, formType, size(forms) AS filingCount
        """
    ).records
    if result:
        for r in result:
            print(f"  {r['cik']} [{r['formType']}]: {r['filingCount']} filings chained")
    else:
        print("  No multi-year filing chains yet (only 1 filing per company/formType)")
    print("Step 2 complete!")


# ============================================================
# STEP 3: ADD STRUCTURED DATA (from 3-add-structured-data.ipynb)
# ============================================================
def step_3_add_structured_data():
    print("\n" + "=" * 60)
    print("STEP 3: Adding Structured Data (Form 13)...")
    print("=" * 60)

    # Load CSV files from all company directories
    all_form13s = []
    csv_files = glob.glob(f"{DATA_DIR}/*/form13.csv")
    for csv_path in csv_files:
        with open(csv_path, mode="r") as csv_file:
            csv_reader = csv.DictReader(csv_file)
            for row in csv_reader:
                all_form13s.append(row)
    print(f"Loaded {len(all_form13s)} Form 13 records from {len(csv_files)} files")

    # Create Company nodes
    gdb.execute_query(
        "CREATE CONSTRAINT unique_company IF NOT EXISTS FOR (n:Company) REQUIRE n.cusip6 IS UNIQUE"
    )

    print("Creating Company nodes...")
    for form13 in all_form13s:
        gdb.execute_query(
            """
            MERGE (com:Company {cusip6: $form13Param.cusip6})
                ON CREATE SET com.name = $form13Param.companyName, com.cusip = $form13Param.cusip
            """,
            form13Param=form13,
        )

    company_count = gdb.execute_query("MATCH (c:Company) RETURN count(c) as cnt").records[0]["cnt"]
    print(f"  Company nodes: {company_count}")

    # Fulltext index for companies
    gdb.execute_query(
        "CREATE FULLTEXT INDEX fullTextCompanyNames IF NOT EXISTS FOR (com:Company) ON EACH [com.names]"
    )

    # Set company names from Form nodes
    gdb.execute_query(
        "MATCH (com:Company), (form:Form) WHERE com.cusip6 = form.cusip6 SET com.names = form.names"
    )

    # Connect Company to Form (FILED)
    print("Creating FILED relationships...")
    gdb.execute_query(
        "MATCH (com:Company), (form:Form) WHERE com.cusip6 = form.cusip6 MERGE (com)-[:FILED]->(form)"
    )

    # Create Manager nodes
    gdb.execute_query(
        "CREATE CONSTRAINT unique_manager IF NOT EXISTS FOR (n:Manager) REQUIRE n.cik IS UNIQUE"
    )
    gdb.execute_query(
        "CREATE FULLTEXT INDEX fullTextManagerNames IF NOT EXISTS FOR (mgr:Manager) ON EACH [mgr.name]"
    )

    print("Creating Manager nodes...")
    for form13 in all_form13s:
        gdb.execute_query(
            """
            MERGE (mgr:Manager {cik: $managerParam.managerCik})
                ON CREATE SET mgr.name = $managerParam.managerName, mgr.address = $managerParam.managerAddress
            """,
            managerParam=form13,
        )

    manager_count = gdb.execute_query("MATCH (m:Manager) RETURN count(m) as cnt").records[0]["cnt"]
    print(f"  Manager nodes: {manager_count}")

    # Create OWNS_STOCK_IN relationships
    print("Creating OWNS_STOCK_IN relationships...")
    for form13 in all_form13s:
        gdb.execute_query(
            """
            MATCH (mgr:Manager {cik: $ownsParam.managerCik}),
                  (com:Company {cusip6: $ownsParam.cusip6})
            MERGE (mgr)-[owns:OWNS_STOCK_IN {reportCalendarOrQuarter: $ownsParam.reportCalendarOrQuarter}]->(com)
                ON CREATE SET owns.value = toFloat($ownsParam.value), owns.shares = toInteger($ownsParam.shares)
            """,
            ownsParam=form13,
        )

    investment_count = gdb.execute_query(
        "MATCH (:Manager)-[owns:OWNS_STOCK_IN]->(:Company) RETURN count(owns) as cnt"
    ).records[0]["cnt"]
    print(f"  OWNS_STOCK_IN relationships: {investment_count}")
    print("Step 3 complete!")


# ============================================================
# HELPERS: idempotent formType backfill + Company-ensuring MERGE
# ============================================================
def step_backfill_form_type(default_form_type="10-K"):
    """Tag any pre-existing Form nodes missing formType with a sensible default.

    The original KG was built before formType was introduced; everything older than
    this change is a 10-K. Safe to run anytime - only touches rows where formType is null.
    """
    print("\n" + "=" * 60)
    print(f"Backfilling formType={default_form_type} on legacy Form nodes...")
    print("=" * 60)
    result = gdb.execute_query(
        """
        MATCH (f:Form) WHERE f.formType IS NULL
        SET f.formType = $formType
        RETURN count(f) AS updated
        """,
        formType=default_form_type,
    ).records
    print(f"  Form nodes updated: {result[0]['updated']}")


def step_ensure_company(form_type="10-Q"):
    """Ensure a (:Company) node exists for each filing of this form type and link FILED.

    Works even if step_3_add_structured_data was never run (form13.csv empty).
    Keys Company by cusip6 from the JSON, pulls name/names/cik from the filing.
    """
    cfg = FORM_TYPE_CONFIG[form_type]
    json_glob = cfg["json_glob"]

    print("\n" + "=" * 60)
    print(f"Ensuring Company nodes + FILED edges for formType={form_type}...")
    print("=" * 60)

    gdb.execute_query(
        "CREATE CONSTRAINT unique_company IF NOT EXISTS FOR (n:Company) REQUIRE n.cusip6 IS UNIQUE"
    )

    all_file_names = glob.glob(f"{DATA_DIR}/*/{json_glob}")
    for file_name in all_file_names:
        obj = json.load(open(file_name))
        form_id = obj.get("formId") or file_name[file_name.rindex("/") + 1 : file_name.rindex(".")]
        gdb.execute_query(
            """
            MERGE (c:Company {cusip6: $cusip6})
                ON CREATE SET c.name = $name, c.names = $names, c.cik = $cik
                ON MATCH  SET c.names = coalesce(c.names, $names),
                              c.name  = coalesce(c.name, $name),
                              c.cik   = coalesce(c.cik, $cik)
            WITH c
            MATCH (f:Form {formId: $formId})
            MERGE (c)-[:FILED]->(f)
            """,
            cusip6=obj["cusip6"],
            name=obj["names"][0],
            names=obj["names"],
            cik=obj["cik"],
            formId=form_id,
        )

    # Also link any existing sibling forms (other form types for the same cusip6)
    # so the 10-K filed previously is under the same Company.
    gdb.execute_query(
        """
        MATCH (c:Company), (f:Form)
        WHERE c.cusip6 = f.cusip6
        MERGE (c)-[:FILED]->(f)
        """
    )
    counts = gdb.execute_query(
        """
        MATCH (c:Company)-[:FILED]->(f:Form)
        RETURN c.name AS company, collect({formType: f.formType, fiscalYear: f.fiscalYear, fiscalQuarter: f.fiscalQuarter}) AS filings
        """
    ).records
    for r in counts:
        print(f"  {r['company']}: {r['filings']}")


# ============================================================
# VERIFICATION
# ============================================================
def verify():
    print("\n" + "=" * 60)
    print("VERIFICATION")
    print("=" * 60)

    # Node counts
    print("\nNode counts:")
    for record in gdb.execute_query(
        "MATCH (n) RETURN labels(n) AS label, count(n) AS count ORDER BY count DESC"
    ).records:
        print(f"  {record['label']}: {record['count']}")

    # Relationship counts
    print("\nRelationship counts:")
    for record in gdb.execute_query(
        "MATCH ()-[r]->() RETURN type(r) AS type, count(r) AS count ORDER BY count DESC"
    ).records:
        print(f"  {record['type']}: {record['count']}")

    # Test chunk vector search via Qdrant
    print("\nChunk vector search test (query: 'What is Apple?'):")
    question_embedding = embeddings_api.embed_query("What is Apple?")
    hits = qdrant.query_points(collection_name="chunks", query=question_embedding, limit=1).points
    if hits:
        chunk_id = hits[0].payload["chunkId"]
        score = hits[0].score
        text_result = gdb.execute_query(
            "MATCH (c:Chunk {chunkId: $cid}) RETURN c.text AS text", cid=chunk_id
        ).records
        print(f"  Score: {score:.4f}")
        if text_result:
            print(f"  Text preview: {text_result[0]['text'][:150]}...")
    else:
        print("  No results found!")

    # Test section vector search via Qdrant
    print("\nSection vector search test (query: 'risk factors'):")
    question_embedding = embeddings_api.embed_query("risk factors")
    hits = qdrant.query_points(collection_name="sections", query=question_embedding, limit=1).points
    if hits:
        section_id = hits[0].payload["sectionId"]
        score = hits[0].score
        sec_result = gdb.execute_query(
            "MATCH (s:Section {sectionId: $sid}) RETURN s.title AS title, s.summary AS summary", sid=section_id
        ).records
        print(f"  Score: {score:.4f}")
        if sec_result:
            print(f"  Title: {sec_result[0]['title']}")
            print(f"  Summary preview: {sec_result[0]['summary'][:150]}...")
    else:
        print("  No results found!")

    # Test subsection vector search via Qdrant
    print("\nSubSection vector search test (query: 'iPhone products'):")
    question_embedding = embeddings_api.embed_query("iPhone products")
    hits = qdrant.query_points(collection_name="subsections", query=question_embedding, limit=3).points
    for h in hits:
        sub_id = h.payload["subSectionId"]
        score = h.score
        print(f"  Score: {score:.4f} | {h.payload.get('title', '')} ({sub_id})")

    print("\nKnowledge Graph construction complete!")


# ============================================================
# MAIN
# ============================================================
if __name__ == "__main__":
    step_0_reset()
    step_1_mvg()
    step_2_expand_context()
    step_3_add_structured_data()
    verify()
    gdb.close()

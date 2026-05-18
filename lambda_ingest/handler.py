"""
AWS Lambda handler for ingesting 10-K / 10-Q SEC filings and earnings call
transcripts into the Knowledge Graph (Neo4j + Qdrant).

Pipeline:
  1. Download HTML from S3
  2. Parse sections (10-K: items 1-16, 10-Q: Part I/II items)
  3. Chunk text + embed in Qdrant
  4. Create hierarchy in Neo4j (Form → Section → SubSection → Chunk)
  5. Create Company node + FILED relationship

Invocation (boto3):
    lambda_client.invoke(
        FunctionName="kg-ingest",
        Payload=json.dumps({
            "s3_bucket": "your-bucket",
            "s3_key": "filings/US68375N1037_20260428_201523.html",
            "form_type": "10-Q",
            "ticker": "nvda",
            "company_name": "NVIDIA CORP",
            "cik": "1045810",
            "cusip6": "045810",
            "fiscal_year": 2026,
            "fiscal_quarter": "Q3",
            "period_of_report": "2025-10-26",
            "filing_date": "2025-11-26"
        })
    )
"""

import hashlib
import json
import os
import re
import time

import boto3
from neo4j import GraphDatabase
from langchain_openai import OpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from parse_10k import extract_sections_from_html, ALL_ITEM_KEYS
from parse_10q import extract_10q_sections, ALL_10Q_ITEMS
from parse_transcript import parse_transcript_json

# --- Config from environment variables ---
NEO4J_URI = os.environ["NEO4J_URI"]
NEO4J_USERNAME = os.environ["NEO4J_USERNAME"]
NEO4J_PASSWORD = os.environ["NEO4J_PASSWORD"]
NEO4J_DATABASE = os.environ.get("NEO4J_DATABASE", "neo4j")
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
QDRANT_URL = os.environ["QDRANT_URL"]
QDRANT_API_KEY = os.environ["QDRANT_API_KEY"]

EMBED_BATCH = 100

# --- Clients (initialized once per Lambda container) ---
s3_client = boto3.client("s3")
neo4j_driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
embeddings_api = OpenAIEmbeddings(api_key=OPENAI_API_KEY)
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=60)

# --- Section title mappings ---
SECTION_TITLES_10K = {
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

SECTION_TITLES_TRANSCRIPT = {
    "prepared_remarks": "Prepared Remarks",
    "qa": "Q&A",
}

ALL_TRANSCRIPT_ITEMS = ["prepared_remarks", "qa"]

_PAGE_HEADER_RE = re.compile(
    r"^.{0,40}\|\s*\d{4}\s+Form\s+10-[KQ]\s*\|\s*\d+$", re.IGNORECASE
)


# --- Neo4j helper ---
def run_cypher(query, **kwargs):
    return neo4j_driver.execute_query(query, database_=NEO4J_DATABASE, **kwargs)


def chunk_id_to_point_id(chunk_id):
    """Deterministic Qdrant point ID from chunkId string (avoids duplicates on re-run)."""
    h = hashlib.md5(chunk_id.encode()).hexdigest()
    return int(h[:15], 16)


# --- Text helpers ---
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
            and not stripped.endswith((".", ",", ";", ":", "%", "?", "!"))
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


# ==================================================================
# STEP 1: Parse HTML → extract sections
# ==================================================================

def step_parse_html(html_content, form_type):
    """Parse HTML into section dict."""
    if form_type == "10-K":
        sections = extract_sections_from_html(html_content)
        item_keys = ALL_ITEM_KEYS
    else:
        sections = extract_10q_sections(html_content)
        item_keys = ALL_10Q_ITEMS

    # Fill missing
    for k in item_keys:
        if k not in sections:
            sections[k] = ""

    total_chars = sum(len(sections.get(k, "")) for k in item_keys)
    print(f"  Parsed {form_type}: {total_chars:,} chars across {len(item_keys)} sections")
    return sections, item_keys


# ==================================================================
# STEP 2: Chunk text + embed in Qdrant + write Chunk nodes to Neo4j
# ==================================================================

def step_chunks(sections, item_keys, form_id, meta):
    """Split sections into chunks, write to Neo4j and Qdrant."""
    print("  Step: Chunks + Embeddings")
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=2000, chunk_overlap=200, length_function=len
    )

    chunks = []
    for item in item_keys:
        text = sections.get(item, "")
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
                    "names": meta["names"],
                    "cik": meta["cik"],
                    "cusip6": meta["cusip6"],
                    "source": meta["source"],
                })
    print(f"    {len(chunks)} chunks prepared")

    if not chunks:
        print("    WARNING: No chunks generated — empty filing?")
        return

    # Ensure constraints
    run_cypher("CREATE CONSTRAINT unique_chunk IF NOT EXISTS FOR (c:Chunk) REQUIRE c.chunkId IS UNIQUE")

    # Batch MERGE chunks
    BATCH = 200
    for i in range(0, len(chunks), BATCH):
        batch = chunks[i: i + BATCH]
        run_cypher(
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
    print(f"    Merged {len(chunks)} chunk nodes in Neo4j")

    # Ensure Qdrant collection
    dims = len(embeddings_api.embed_query("test"))
    if not qdrant.collection_exists("chunks"):
        qdrant.create_collection(
            collection_name="chunks",
            vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
        )

    # Batch embed + upsert to Qdrant (deterministic IDs from chunkId)
    texts = [c["text"] for c in chunks]
    for i in range(0, len(texts), EMBED_BATCH):
        batch_texts = texts[i: i + EMBED_BATCH]
        batch_chunks = chunks[i: i + EMBED_BATCH]
        embeddings = embeddings_api.embed_documents(batch_texts)
        points = [
            PointStruct(
                id=chunk_id_to_point_id(c["chunkId"]),
                vector=emb,
                payload={
                    "chunkId": c["chunkId"],
                    "formId": c["formId"],
                    "item": c["item"],
                    "subSectionSlug": c["subSectionSlug"],
                    "chunkSeqId": c["chunkSeqId"],
                },
            )
            for c, emb in zip(batch_chunks, embeddings)
        ]
        qdrant.upsert(collection_name="chunks", points=points)
        print(f"    Embedded {min(i + EMBED_BATCH, len(texts))}/{len(texts)}")

    # NEXT linked-list relationships
    print("    Creating NEXT relationships...")
    sub_slugs = run_cypher(
        "MATCH (c:Chunk) WHERE c.formId = $fid RETURN DISTINCT c.item AS item, c.subSectionSlug AS slug",
        fid=form_id,
    ).records
    for r in sub_slugs:
        run_cypher(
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
    print("    Chunks done.")


# ==================================================================
# STEP 3: Hierarchy — Form / Section / SubSection nodes + relationships
# ==================================================================

def step_hierarchy(sections, item_keys, form_id, meta, form_type):
    """Create Form, Section, SubSection nodes and all relationships."""
    print("  Step: Hierarchy")
    if form_type == "10-K":
        section_titles = SECTION_TITLES_10K
    elif form_type == "10-Q":
        section_titles = SECTION_TITLES_10Q
    else:
        section_titles = SECTION_TITLES_TRANSCRIPT

    # Ensure constraints
    run_cypher("CREATE CONSTRAINT unique_form IF NOT EXISTS FOR (n:Form) REQUIRE n.formId IS UNIQUE")
    run_cypher("CREATE CONSTRAINT unique_section IF NOT EXISTS FOR (s:Section) REQUIRE s.sectionId IS UNIQUE")
    run_cypher("CREATE CONSTRAINT unique_subsection IF NOT EXISTS FOR (ss:SubSection) REQUIRE ss.subSectionId IS UNIQUE")

    # Create Form node
    form_info = {
        "formId": form_id,
        "formType": form_type,
        "names": meta["names"],
        "cik": meta["cik"],
        "cusip6": meta["cusip6"],
        "source": meta["source"],
        "fiscalYear": meta["fiscal_year"],
        "fiscalYearEnd": meta.get("fiscal_year_end", ""),
        "fiscalQuarter": meta.get("fiscal_quarter", ""),
        "periodOfReport": meta.get("period_of_report", ""),
        "filingDate": meta.get("filing_date", ""),
    }
    run_cypher(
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

    section_count = 0
    subsection_count = 0

    for item_key in item_keys:
        item_text = sections.get(item_key, "")
        section_id = f"{form_id}-{item_key}"
        sec = {
            "sectionId": section_id,
            "formId": form_id,
            "item": item_key,
            "title": section_titles.get(item_key, item_key),
            "names": meta["names"],
            "cik": meta["cik"],
            "cusip6": meta["cusip6"],
            "source": meta["source"],
        }
        run_cypher(
            """
            MERGE (s:Section {sectionId: $sp.sectionId})
                ON CREATE SET s.formId = $sp.formId, s.item = $sp.item,
                    s.title = $sp.title, s.names = $sp.names,
                    s.cik = $sp.cik, s.cusip6 = $sp.cusip6, s.source = $sp.source
            """,
            sp=sec,
        )
        section_count += 1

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
                "names": meta["names"],
                "cik": meta["cik"],
                "cusip6": meta["cusip6"],
                "source": meta["source"],
            }
            run_cypher(
                """
                MERGE (ss:SubSection {subSectionId: $sp.subSectionId})
                    ON CREATE SET ss.formId = $sp.formId, ss.item = $sp.item,
                        ss.title = $sp.title, ss.slug = $sp.slug,
                        ss.names = $sp.names, ss.cik = $sp.cik,
                        ss.cusip6 = $sp.cusip6, ss.source = $sp.source
                """,
                sp=sub,
            )
            subsection_count += 1

    print(f"    Created 1 Form, {section_count} Sections, {subsection_count} SubSections")

    # Relationships
    print("    Creating relationships...")
    run_cypher("MATCH (f:Form {formId:$fid}), (s:Section {formId:$fid}) MERGE (f)-[:HAS_SECTION]->(s)", fid=form_id)
    run_cypher("MATCH (s:Section {formId:$fid}), (ss:SubSection {formId:$fid}) WHERE s.item = ss.item MERGE (s)-[:HAS_SUBSECTION]->(ss)", fid=form_id)
    run_cypher("MATCH (ss:SubSection {formId:$fid}), (c:Chunk {formId:$fid}) WHERE ss.item = c.item AND ss.slug = c.subSectionSlug MERGE (ss)-[:HAS_CHUNK]->(c)", fid=form_id)
    run_cypher("MATCH (ss:SubSection {formId:$fid}), (c:Chunk {formId:$fid}) WHERE ss.item = c.item AND ss.slug = c.subSectionSlug AND c.chunkSeqId = 0 MERGE (ss)-[:FIRST_CHUNK]->(c)", fid=form_id)
    run_cypher("MATCH (c:Chunk {formId:$fid}), (f:Form {formId:$fid}) MERGE (c)-[:PART_OF]->(f)", fid=form_id)

    # NEXT_FILING chain
    run_cypher(
        """
        MATCH (f:Form)
        WHERE f.cik = $cik AND f.formType = $formType AND f.fiscalYear IS NOT NULL
        WITH f ORDER BY f.fiscalYear ASC, coalesce(f.periodOfReport,'') ASC
        WITH collect(f) AS forms
        WHERE size(forms) > 1
        CALL apoc.nodes.link(forms, "NEXT_FILING", {avoidDuplicates: true})
        RETURN size(forms)
        """,
        cik=meta["cik"],
        formType=form_type,
    )
    print("    Hierarchy done.")


# ==================================================================
# STEP 4: Company node + FILED
# ==================================================================

def step_company(meta, form_id):
    """Create Company node and FILED relationship."""
    print("  Step: Company")
    run_cypher("CREATE CONSTRAINT unique_company IF NOT EXISTS FOR (n:Company) REQUIRE n.cusip6 IS UNIQUE")

    run_cypher(
        """
        MERGE (c:Company {cusip6: $cusip6})
            ON CREATE SET c.name = $name, c.names = $names, c.cik = $cik
            ON MATCH  SET c.names = coalesce(c.names, $names), c.name = coalesce(c.name, $name)
        WITH c
        MATCH (f:Form {formId: $fid})
        MERGE (c)-[:FILED]->(f)
        """,
        cusip6=meta["cusip6"],
        name=meta["names"][0],
        names=meta["names"],
        cik=meta["cik"],
        fid=form_id,
    )
    print("    Company done.")


# ==================================================================
# Lambda handler
# ==================================================================

def lambda_handler(event, context):
    """
    Main Lambda entry point.

    Required event fields:
        s3_bucket, s3_key, form_type, ticker, company_name,
        cik, cusip6, fiscal_year, fiscal_quarter (for 10-Q),
        period_of_report, filing_date
    """
    t0 = time.time()

    # Validate required fields
    required = ["s3_bucket", "s3_key", "form_type", "ticker",
                "company_name", "cik", "cusip6", "fiscal_year"]
    missing = [f for f in required if f not in event]
    if missing:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": f"Missing required fields: {missing}"})
        }

    form_type = event["form_type"]
    if form_type not in ("10-K", "10-Q", "Transcript"):
        return {
            "statusCode": 400,
            "body": json.dumps({"error": f"Invalid form_type: {form_type}. Must be '10-K', '10-Q', or 'Transcript'."})
        }

    if form_type in ("10-Q", "Transcript") and "fiscal_quarter" not in event:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": f"fiscal_quarter is required for {form_type}."})
        }

    # Build metadata
    ticker = event["ticker"].lower()
    form_type_tags = {"10-Q": "10q", "10-K": "10k", "Transcript": "transcript"}
    form_type_tag = form_type_tags[form_type]
    period = event.get("period_of_report", "")
    if form_type == "Transcript":
        q = event.get("fiscal_quarter", "").lower()
        form_id = f"{ticker}-transcript-{q}-{event['fiscal_year']}"
    elif period:
        form_id = f"{ticker}-{form_type_tag}-{period}"
    else:
        form_id = f"{ticker}-{form_type_tag}-{event['fiscal_year']}"
    s3_source = f"s3://{event['s3_bucket']}/{event['s3_key']}"

    meta = {
        "names": [event["company_name"]],
        "cik": str(event["cik"]),
        "cusip6": str(event["cusip6"]),
        "source": s3_source,
        "fiscal_year": int(event["fiscal_year"]),
        "fiscal_quarter": event.get("fiscal_quarter", ""),
        "period_of_report": period,
        "filing_date": event.get("filing_date", ""),
        "fiscal_year_end": event.get("fiscal_year_end", ""),
    }

    print(f"Ingesting {form_type} for {event['company_name']} ({ticker})")
    print(f"  Form ID: {form_id}")
    print(f"  Source:  {s3_source}")

    # 1. Download from S3
    print("  Downloading from S3...")
    response = s3_client.get_object(Bucket=event["s3_bucket"], Key=event["s3_key"])
    file_bytes = response["Body"].read()
    print(f"  Downloaded {len(file_bytes):,} bytes")

    # 2. Parse
    if form_type == "Transcript":
        print("  Parsing transcript JSON...")
        transcript_data = json.loads(file_bytes.decode("utf-8"))
        parsed = parse_transcript_json(transcript_data)
        sections = {
            "prepared_remarks": parsed["prepared_remarks"],
            "qa": parsed["qa"],
        }
        item_keys = ALL_TRANSCRIPT_ITEMS
        print(f"  Parsed Transcript: {parsed['turn_count']} turns "
              f"(prepared={parsed['prepared_turn_count']}, qa={parsed['qa_turn_count']})")
        total_chars = sum(len(v) for v in sections.values())
        print(f"  Prepared Remarks: {len(sections['prepared_remarks']):,} chars")
        print(f"  Q&A: {len(sections['qa']):,} chars")
    else:
        html_content = file_bytes.decode("utf-8")
        print("  Parsing HTML sections...")
        sections, item_keys = step_parse_html(html_content, form_type)

    # 3. Chunk + embed
    step_chunks(sections, item_keys, form_id, meta)

    # 4. Hierarchy
    step_hierarchy(sections, item_keys, form_id, meta, form_type)

    # 5. Company
    step_company(meta, form_id)

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s")

    # Verify
    counts = {}
    for label in ["Form", "Section", "SubSection", "Chunk"]:
        cnt = run_cypher(f"MATCH (n:{label}) WHERE n.formId = $fid RETURN count(n) AS c", fid=form_id).records[0]["c"]
        counts[label] = cnt
    print(f"  Counts for {form_id}: {counts}")

    return {
        "statusCode": 200,
        "body": json.dumps({
            "form_id": form_id,
            "form_type": form_type,
            "company": event["company_name"],
            "elapsed_seconds": round(elapsed, 1),
            "counts": counts,
        })
    }

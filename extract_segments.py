"""
Extract structured segment, geographic, and disaggregated revenue from any
company's 10-K or 10-Q filing in the Knowledge Graph.

Outputs strict JSON with three revenue classifications:
  - segment_revenue   (business units / operating segments)
  - geographic_revenue (region / country)
  - disaggregated_revenue (product lines, verticals, contract types)

Usage:
    .venv/bin/python extract_segments.py                     # interactive picker
    .venv/bin/python extract_segments.py --form-id <id>      # specific filing
"""

import argparse
import json
import os
import re
import sys

from dotenv import load_dotenv
from neo4j import GraphDatabase
from openai import OpenAI
from qdrant_client import QdrantClient

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
DATA_DIR = os.path.join(ROOT_DIR, os.getenv("DATA_DIR", "data"))

driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))

# OpenAI client for embeddings only
openai_client = OpenAI(api_key=OPENAI_API_KEY)

# DeepSeek client for LLM extraction
deepseek_client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url="https://api.deepseek.com")

# Qdrant client for vector search
qdrant_client = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

# Keywords to locate segment/revenue sections (case-insensitive substring match)
SEGMENT_KEYWORDS = [
    "revenue disaggregated by",
    "disaggregated revenue",
    "revenue by segment",
    "segment reporting",
    "reportable segments",
    "business segments",
    "operating segments",
    "geographic revenue",
    "revenue by geography",
    "revenue from contracts with customers",
    "segment information",
    "revenue breakdown",
    "revenue by operational category",
    "net sales by reportable segment",
    "net sales by similar",
    "segment net sales",
    "segment operating income",
    "revenue by product",
    "revenue by service",
    "asc 606",
    "ifrs 15",
    "notes to consolidated financial statements",
]

# Vector queries to cast a wider semantic net
VECTOR_QUERIES = [
    "revenue disaggregated by segment and geography",
    "segment reporting operating income by business unit",
    "net sales breakdown by product category and region",
    "reportable segments revenue and operating results",
    "revenue from contracts with customers by product and service line",
]


# ============================================================
# GRAPH QUERIES
# ============================================================
def list_filings():
    """Return all filings (10-K and 10-Q) grouped by company."""
    with driver.session(database=NEO4J_DATABASE) as session:
        rows = session.run(
            """
            MATCH (c:Company)-[:FILED]->(f:Form)
            WHERE f.formType IN ['10-K', '10-Q']
            WITH c.names[0] AS company, f
            ORDER BY f.fiscalYear DESC, coalesce(f.fiscalQuarter, '') DESC
            RETURN company,
                   f.formId AS formId,
                   f.formType AS formType,
                   f.fiscalYear AS fiscalYear,
                   f.fiscalQuarter AS fiscalQuarter,
                   f.periodOfReport AS periodOfReport
            ORDER BY company, f.formType, f.fiscalYear DESC
            """
        )
        return [dict(r) for r in rows]


def pick_company():
    """Ask the user which company/filing to extract segments for."""
    filings = list_filings()
    if not filings:
        print("No companies with 10-K or 10-Q filings found in the graph.")
        sys.exit(1)

    print("\nAvailable filings in the Knowledge Graph:\n")
    for i, f in enumerate(filings, 1):
        fy = f["fiscalYear"] or "?"
        fq = f["fiscalQuarter"] or ""
        fq_str = f" {fq}" if fq else ""
        print(f"  [{i}] {f['company']:<30} {f['formType']:<6} FY{fy}{fq_str}")

    while True:
        try:
            raw = input(f"\nWhich filing? [1-{len(filings)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(0)
        if raw.isdigit() and 1 <= int(raw) <= len(filings):
            chosen = filings[int(raw) - 1]
            scope = {
                "company": chosen["company"],
                "formId": chosen["formId"],
                "formType": chosen["formType"],
                "fiscalYear": chosen.get("fiscalYear"),
                "fiscalQuarter": chosen.get("fiscalQuarter", ""),
                "periodOfReport": chosen.get("periodOfReport", ""),
            }
            fq = f" {scope['fiscalQuarter']}" if scope['fiscalQuarter'] else ""
            print(f"\n  -> {scope['company']} {scope['formType']} FY{scope['fiscalYear']}{fq} (formId={scope['formId']})\n")
            return scope
        print(f"  Enter a number between 1 and {len(filings)}.")


def derive_ticker(form_id, company):
    """Best-effort ticker derivation from formId or company name."""
    # formId often starts with ticker (e.g. "fang-10q-2025-09-30")
    parts = form_id.split("-")
    if parts and parts[0].isalpha() and len(parts[0]) <= 5:
        return parts[0].upper()
    # Accession-based formId — try first word of company
    return company.split()[0].upper()


# ============================================================
# CHUNK RETRIEVAL
# ============================================================
# Subsection slug/title keywords — grab ALL chunks from matching subsections
# so that numeric tables adjacent to narrative text are never missed.
SUBSECTION_SLUG_KEYWORDS = [
    "segment", "geographic", "disaggregat", "revenue", "net-sales",
    "operating-income", "product-line", "product-category",
    "business-unit", "reportable", "by-region", "by-country",
    "compute", "networking", "graphics", "gaming", "automotive",
    "data-center", "professional-visual", "cloud", "advertising",
    "financial-information-by",
    "note-2", "note-3", "note-4", "notes-to-consolidated",
    "notes-to-financial", "asc-606", "contract-with-customer",
    "income-statement", "condensed-consolidated-statement",
]


RAW_SEARCH_KEYWORDS = [
    "segment information", "segment reporting", "operating segments",
    "reportable segments", "geographic revenue", "revenue by geographic",
    "disaggregated revenue", "revenue from contracts with customers",
    "revenue by end market", "net sales by reportable segment",
    "revenue by product", "revenue by service",
    "average price", "realized price", "production data",
    "results of operations",
]


def _locate_raw_filing(form_id, form_type):
    """Find the raw filing JSON on disk and return parsed dict, or None."""
    import glob as _glob

    form_dir = "form10k" if form_type == "10-K" else "form10q"
    pattern = os.path.join(DATA_DIR, "**", form_dir, f"{form_id}.json")
    matches = _glob.glob(pattern, recursive=True)
    if not matches:
        pattern2 = os.path.join(DATA_DIR, "**", form_dir, "*.json")
        for p in _glob.glob(pattern2, recursive=True):
            try:
                with open(p) as f:
                    d = json.load(f)
                if d.get("formId") == form_id:
                    matches = [p]
                    break
            except (json.JSONDecodeError, KeyError):
                continue

    if not matches:
        return None

    with open(matches[0]) as f:
        return json.load(f)


def detect_unit_multiplier(form_id, form_type):
    """Detect whether the filing reports values in thousands, millions, etc.
    Returns a string like 'thousands', 'millions', or 'units' (no scaling)."""
    data = _locate_raw_filing(form_id, form_type)
    if not data:
        return "units"

    if form_type == "10-Q":
        sections_to_check = ["part1_item1", "part1_item2"]
    else:
        sections_to_check = ["item7", "item8", "item15"]

    for section_key in sections_to_check:
        text = data.get(section_key, "")
        if not isinstance(text, str):
            continue
        # Check first 5000 chars of each section for unit declaration
        header = text[:5000].lower()
        if "in thousands" in header:
            return "thousands"
        if "in millions" in header:
            return "millions"
        if "in billions" in header:
            return "billions"

    return "units"


def find_raw_filing_text(form_id, form_type):
    """Search the local data directory for the raw filing JSON and extract
    text windows around segment/geographic/revenue tables.
    Returns a list of pseudo-chunk dicts."""
    data = _locate_raw_filing(form_id, form_type)
    if not data:
        return []

    raw_chunks = []
    # For 10-Q, financial statements are in part1_item1; for 10-K, in item8
    # Also scan additional sections to catch Notes to Financial Statements
    if form_type == "10-Q":
        sections_to_scan = ["part1_item1", "part1_item2"]
    else:
        sections_to_scan = ["item7", "item8", "item15"]

    for section_key in sections_to_scan:
        text = data.get(section_key, "")
        if not isinstance(text, str) or len(text) < 100:
            continue
        text_lower = text.lower()
        # Find windows around each keyword match
        for kw in RAW_SEARCH_KEYWORDS:
            start = 0
            while True:
                idx = text_lower.find(kw, start)
                if idx == -1:
                    break
                # Extract a wider window of ~6000 chars to capture full tables
                win_start = max(0, idx - 1000)
                win_end = min(len(text), idx + 5000)
                window = text[win_start:win_end]
                raw_chunks.append({
                    "chunkId": f"raw-{section_key}-{idx}",
                    "text": window,
                    "item": section_key,
                    "subslug": "raw-filing-text",
                    "subTitle": f"Raw filing text around '{kw}'",
                })
                start = idx + len(kw)

    # Deduplicate overlapping windows
    if raw_chunks:
        raw_chunks.sort(key=lambda c: (c["item"], c["chunkId"]))
        deduped = [raw_chunks[0]]
        for rc in raw_chunks[1:]:
            # Skip if this window overlaps significantly with the previous one
            prev = deduped[-1]
            if rc["item"] == prev["item"] and rc["text"][:200] in prev["text"]:
                continue
            deduped.append(rc)
        raw_chunks = deduped

    return raw_chunks


def find_segment_chunks(form_id, form_type="10-K"):
    """Four-pass retrieval: raw filing text + subsection slug match + keyword match + vector similarity, deduplicated.
    Also detects and returns the filing's unit multiplier."""
    seen_ids = set()
    chunks = []

    # Detect unit multiplier (thousands, millions, etc.)
    unit_multiplier = detect_unit_multiplier(form_id, form_type)
    print(f"  Unit multiplier detected: {unit_multiplier}")

    # Pass 0: raw filing JSON — extract text windows around revenue tables
    raw_chunks = find_raw_filing_text(form_id, form_type)
    for rc in raw_chunks:
        if rc["chunkId"] not in seen_ids:
            seen_ids.add(rc["chunkId"])
            chunks.append(rc)
    print(f"  Raw filing text: {len(raw_chunks)} windows")

    with driver.session(database=NEO4J_DATABASE) as session:
        # Pass 1: subsection slug/title match — grab ALL chunks from relevant subsections
        rows = session.run(
            """
            MATCH (f:Form {formId: $formId})-[:HAS_SECTION]->(s:Section)
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            WHERE any(kw IN $slugKeywords WHERE toLower(ss.slug) CONTAINS kw
                                             OR toLower(coalesce(ss.title, '')) CONTAINS kw)
            RETURN c.chunkId AS chunkId,
                   c.text AS text,
                   s.item AS item,
                   ss.slug AS subslug,
                   ss.title AS subTitle
            ORDER BY s.item, c.chunkSeqId
            """,
            formId=form_id,
            slugKeywords=SUBSECTION_SLUG_KEYWORDS,
        )
        for r in rows:
            if r["chunkId"] not in seen_ids:
                seen_ids.add(r["chunkId"])
                chunks.append(dict(r))

        print(f"  Subsection slug match: {len(chunks)} chunks")

        # Pass 2: keyword match on chunk text
        rows = session.run(
            """
            MATCH (f:Form {formId: $formId})-[:HAS_SECTION]->(s:Section)
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            WHERE any(kw IN $keywords WHERE toLower(c.text) CONTAINS kw)
            RETURN c.chunkId AS chunkId,
                   c.text AS text,
                   s.item AS item,
                   ss.slug AS subslug,
                   ss.title AS subTitle
            ORDER BY s.item, c.chunkSeqId
            """,
            formId=form_id,
            keywords=SEGMENT_KEYWORDS,
        )
        added_kw = 0
        for r in rows:
            if r["chunkId"] not in seen_ids:
                seen_ids.add(r["chunkId"])
                chunks.append(dict(r))
                added_kw += 1

        print(f"  Keyword match: +{added_kw} new chunks")

        # Pass 3: vector similarity via Qdrant
        for vq in VECTOR_QUERIES:
            embedding = openai_client.embeddings.create(
                input=vq, model="text-embedding-ada-002"
            ).data[0].embedding

            hits = qdrant_client.query_points(
                collection_name="chunks",
                query=embedding,
                query_filter={
                    "must": [{"key": "formId", "match": {"value": form_id}}]
                },
                score_threshold=0.78,
                limit=20,
            ).points
            chunk_ids = [h.payload["chunkId"] for h in hits if h.payload["chunkId"] not in seen_ids]

            if chunk_ids:
                rows = session.run(
                    """
                    MATCH (f:Form {formId: $formId})-[:HAS_SECTION]->(s:Section)
                          -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(node:Chunk)
                    WHERE node.chunkId IN $chunkIds
                    RETURN node.chunkId AS chunkId,
                           node.text AS text,
                           s.item AS item,
                           ss.slug AS subslug,
                           ss.title AS subTitle
                    ORDER BY s.item, node.chunkSeqId
                    """,
                    formId=form_id,
                    chunkIds=chunk_ids,
                )
                added = 0
                for r in rows:
                    if r["chunkId"] not in seen_ids:
                        seen_ids.add(r["chunkId"])
                        chunks.append(dict(r))
                        added += 1
            else:
                added = 0
            print(f"  Vector query '{vq[:50]}...': +{added} new chunks")

    chunks.sort(key=lambda c: (c["item"], c["subslug"], c["chunkId"]))
    print(f"  Total unique chunks: {len(chunks)}")
    return chunks, unit_multiplier


# ============================================================
# LLM EXTRACTION
# ============================================================
def extract_breakdown(chunks, scope, unit_multiplier="units"):
    """Send retrieved chunks to DeepSeek for structured JSON extraction."""
    company = scope["company"]
    form_type = scope["formType"]
    fy = scope.get("fiscalYear", "")
    fq = scope.get("fiscalQuarter", "")
    ticker = derive_ticker(scope["formId"], company)
    period = f"FY{fy} {fq}".strip()
    period_date = scope.get("periodOfReport", "")

    context = "\n\n---\n\n".join(
        f"[{c['item']} / {c['subslug']} -- {c.get('subTitle', '')}]\n{c['text']}"
        for c in chunks
    )

    # Build unit multiplier instruction
    if unit_multiplier == "thousands":
        unit_instruction = (
            "CRITICAL — UNIT SCALING: This filing reports all values IN THOUSANDS. "
            "You MUST multiply every extracted number by 1,000 to convert to absolute "
            "dollars. For example, if the table shows 1,576,864 it means $1,576,864,000."
        )
    elif unit_multiplier == "millions":
        unit_instruction = (
            "CRITICAL — UNIT SCALING: This filing reports all values IN MILLIONS. "
            "You MUST multiply every extracted number by 1,000,000 to convert to absolute "
            "dollars. For example, if the table shows 342,721 it means $342,721,000,000."
        )
    elif unit_multiplier == "billions":
        unit_instruction = (
            "CRITICAL — UNIT SCALING: This filing reports all values IN BILLIONS. "
            "You MUST multiply every extracted number by 1,000,000,000 to convert to "
            "absolute dollars."
        )
    else:
        unit_instruction = (
            "Check whether the filing header or table captions state that values are "
            "'in thousands', 'in millions', or 'in billions'. If so, multiply every "
            "extracted number by the appropriate factor (1,000 / 1,000,000 / 1,000,000,000) "
            "to produce absolute dollar values."
        )

    system_prompt = f"""You are a financial data extraction engine.
Your task is to extract "Segment Revenue", "Geographic Revenue", and "Disaggregated Revenue" from the provided financial filing content.

INPUT:
- Company Name: {company}
- Ticker: {ticker}
- Filing Type: {form_type}
- Period: {period}
- Perioddate: {period_date}

{unit_instruction}

INSTRUCTIONS:

1. IDENTIFY RELEVANT SECTIONS
Scan the ENTIRE content thoroughly and locate ALL sections containing revenue
breakdown. Pay special attention to:
- Notes to Financial Statements (especially Note 2, Note 3, or wherever
  "Revenue from Contracts with Customers" / ASC 606 / IFRS 15 disclosures appear)
- Segment Information / Segment Reporting notes
- MD&A revenue discussion
- Income statement / condensed consolidated statements

Keywords to search (case-insensitive):
"Revenue disaggregated by", "Disaggregated Revenue", "Revenue by Segment",
"Segment Reporting", "Reportable Segments", "Business Segments",
"Operating Segments", "Geographic Revenue", "Revenue by Geography",
"Revenue from Contracts with Customers", "Segment Information",
"Revenue Breakdown", "Revenue by Operational Category",
"Net sales by reportable segment", "Net sales by similar products"

2. EXTRACT TABLE DATA — COMPLETENESS IS CRITICAL

From identified sections, extract structured data. You MUST extract EVERY SINGLE
LINE ITEM from each revenue table — do not truncate, summarize, or skip any rows.
If a table has 10 rows, all 10 must appear in the output.

IMPORTANT: The input text is extracted from HTML tables. Due to parsing,
some numeric cells may appear blank or missing while others are present.
When a line item's value is missing or blank:
- Look for the SAME line item in other tables (e.g., disaggregated-by-basin tables,
  income statement, or summary tables) and use that value.
- If a total row IS present (e.g., "Total revenue" = $3,914) and individual items
  partially sum to it, try to derive missing values from subtotals.
- NEVER output 0 for a revenue line item unless it is explicitly stated as zero,
  negative, or "—" in the filing. If a value is truly unavailable, omit that line
  item rather than guessing zero.
- If production volumes AND average realized prices per unit are available
  (e.g., Oil: 46,345 MBbls at $64.60/Bbl), you may compute revenue as
  volume × price when the direct revenue number is missing from the table.
  Show the computed value in the output.

3. CLASSIFY DATA INTO TYPES
Classify extracted data into:

A. SEGMENT REVENUE
- Based on business units / operating segments that are defined by
  BUSINESS FUNCTION, PRODUCT, or SERVICE — NOT by geography.
  (e.g., Cloud, Advertising, Devices, Retail, BFSI, Pharma, etc.)
- If a company's reportable segments are purely geographic names
  (e.g., "North America", "International", "EMEA", "Asia-Pacific"),
  those belong in GEOGRAPHIC REVENUE, not here. Only include them
  in segment_revenue if there is NO other business-unit breakdown.
- HYBRID CASE: If a company reports segments that mix geography and
  business function (e.g., "North America", "International", "AWS"),
  place the geographically-named ones (North America, International)
  in GEOGRAPHIC REVENUE and the business-function ones (AWS) in
  SEGMENT REVENUE. Then also include ALL of them together in
  SEGMENT REVENUE only if there is no separate geographic table.
- If the company has only one reportable segment, include a single entry
  (e.g., "Single Reportable Segment" with total revenue)

B. GEOGRAPHIC REVENUE
- Based on region/country
  (e.g., North America, India, UK, Europe, ROW, Rest of world)
- If the company's reportable segments ARE geographic (e.g., Amazon's
  "North America" and "International"), use those as geographic_revenue.
- IMPORTANT: Include ALL geographic line items from the table, including
  "Rest of world", "Other countries", and any reconciliation items
  like "Hedging gains (losses)" or "Eliminations" so that the geographic
  total reconciles with total revenue from the income statement.

C. DISAGGREGATED REVENUE
- Based on:
  - Product / service lines (e.g., Online stores, Physical stores,
    Third-party seller services, Advertising, Subscriptions)
  - Industry verticals
  - Customer types
  - Contract types
  - Individual product revenues (e.g., Mounjaro, Zepbound for pharma)
- Extract ALL line items — do NOT stop after 2-3 items. If the filing
  shows 8 disaggregated categories, output all 8.

4. PERIOD SELECTION (CRITICAL)

- For 10-K filings: extract FULL FISCAL YEAR (annual) figures only.
- For 10-Q filings: extract SINGLE QUARTER figures only (e.g., "Three Months Ended"),
  NOT year-to-date / "Nine Months Ended" / cumulative figures.
  Tables often show both quarterly and YTD columns side by side — you MUST pick only
  the single-quarter column (the one with the SMALLER value for the current period).
- If only YTD figures are available and no single-quarter breakdown exists, use YTD
  but note it in the segment name suffix like "(YTD)".

5. CLEANING RULES

- Normalize numbers (remove commas, keep full values)
- Convert all values into numeric format
- Preserve original segment naming (no rewording)
- {unit_instruction}
- Extract ALL segments/categories — do not skip any. Every line item in a revenue
  table that is not a subtotal or total row must appear in the output.
- DO NOT skip "Rest of world", "Other", or catch-all categories.

6. TOTAL REVENUE (CRITICAL)

You MUST extract the company's TOTAL REVENUE (or "Total net sales" / "Total net
revenues") from the income statement or segment totals and place it in the
"total_revenue" field. This is the single top-line number that all breakdowns
should reconcile to.

7. RECONCILIATION CHECK (CRITICAL)

After extraction, verify:
- The SUM of segment_revenue items should approximately equal total_revenue.
- The SUM of geographic_revenue items should approximately equal total_revenue.
- The SUM of disaggregated_revenue items should approximately equal total_revenue
  (unless disaggregated only covers a subset like "Google Services revenue").
- If there is a mismatch, you are likely missing line items. Go back and
  re-check the tables for any rows you may have skipped (e.g., "APAC",
  "Other", "Rest of world", "Hedging gains/losses", "Corporate/Eliminations",
  "Google Network", "Subscriptions, platforms and devices").

8. OUTPUT FORMAT (STRICT JSON)
Return output in this EXACT JSON format and NOTHING ELSE (no markdown fences, no commentary):

{{
  "company": "{company}",
  "ticker": "{ticker}",
  "currency": "USD",
  "period": "{period}",
  "perioddate": "{period_date}",
  "total_revenue": 0,
  "segment_revenue": [
    {{
      "segment": "Segment Name",
      "revenue": 0
    }}
  ],
  "geographic_revenue": [
    {{
      "region": "Region Name",
      "revenue": 0
    }}
  ],
  "disaggregated_revenue": [
    {{
      "category": "Category Name",
      "revenue": 0
    }}
  ]
}}

9. EDGE CASE HANDLING
- If multiple tables exist -> extract ALL and merge
- If same segment appears multiple times -> keep latest period
- If no data found for a category -> return empty array []
- Revenue values MUST be numeric (no dollar signs, no commas, no text)
- Negative values (like hedging losses) should be negative numbers

10. IMPORTANT RULES

- Do NOT hallucinate data
- Extract ONLY from the provided content
- Do NOT summarize -- only structured extraction
- Prefer tables over paragraphs
- If both standalone and consolidated present -> prioritize CONSOLIDATED
- Return ONLY valid JSON, no other text
- COMPLETENESS over brevity — it is better to include too many line items
  than too few"""

    response = deepseek_client.chat.completions.create(
        model="deepseek-chat",
        temperature=0.0,
        max_tokens=8192,
        messages=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    f"Filing content from {company}'s {form_type} ({period}):\n\n"
                    f"{context}"
                ),
            },
        ],
    )

    choice = response.choices[0]
    if choice.finish_reason == "length":
        print("  WARNING: Response was truncated due to token limit. Output may be incomplete.")

    raw = choice.message.content.strip()

    # Strip markdown code fences if present
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*\n?", "", raw)
        raw = re.sub(r"\n?```\s*$", "", raw)

    return raw

def clean_zero_values(data):
    """Remove entries with revenue = 0 that are likely parsing artifacts
    (HTML-to-text conversion drops values from multi-column XBRL tables)."""
    cleaned = 0
    for key in ("segment_revenue", "geographic_revenue", "disaggregated_revenue"):
        items = data.get(key, [])
        if not items:
            continue
        rev_field = "revenue"
        original_len = len(items)
        data[key] = [item for item in items if item.get(rev_field, 0) != 0]
        removed = original_len - len(data[key])
        if removed:
            cleaned += removed
    if cleaned:
        print(f"  Removed {cleaned} line items with $0 revenue (likely missing from parsed text)")
    return data

# Geographic keywords — if a segment name matches any of these patterns,
# it is geographic, not a business-unit segment.
GEO_PATTERNS = [
    "north america", "south america", "latin america", "americas",
    "international", "domestic",
    "united states", "u.s.", "us ", "canada", "mexico", "brazil",
    "europe", "emea", "eme ", "eu ", "uk", "united kingdom", "germany",
    "france", "italy", "spain", "netherlands",
    "asia", "apac", "asia-pacific", "asia pacific", "japan", "china",
    "india", "korea", "greater china", "rest of asia",
    "middle east", "africa", "mea",
    "rest of world", "rest of the world", "row", "other countries",
    "other regions",
]


def reclassify_geo_segments(data):
    """Move geographically-named entries from segment_revenue to
    geographic_revenue. Keeps true business-unit segments in place."""
    segments = data.get("segment_revenue", [])
    if not segments:
        return data

    geo_items = []
    biz_items = []
    for item in segments:
        name = item.get("segment", "").lower().strip()
        if name == "total revenue":
            continue  # skip total — it gets re-added later
        is_geo = any(pat in name for pat in GEO_PATTERNS)
        if is_geo:
            geo_items.append({"region": item["segment"], "revenue": item["revenue"]})
        else:
            biz_items.append(item)

    # Only reclassify if there's a mix (some geo + some biz) or all geo
    if geo_items:
        data["segment_revenue"] = biz_items
        # Merge into geographic_revenue (avoid duplicates)
        existing_geo = data.get("geographic_revenue", [])
        existing_names = {g.get("region", "").lower() for g in existing_geo}
        for g in geo_items:
            if g["region"].lower() not in existing_names:
                existing_geo.append(g)
        data["geographic_revenue"] = existing_geo
        moved = [g["region"] for g in geo_items]
        print(f"  Reclassified {len(geo_items)} geographic segments: {', '.join(moved)}")

    return data


# ============================================================
# OUTPUT FORMATTING
# ============================================================
def format_markdown(data):
    """Convert the JSON extraction to a readable Markdown report."""
    lines = []
    company = data.get("company", "Unknown")
    ticker = data.get("ticker", "")
    currency = data.get("currency", "USD")
    period = data.get("period", "")

    lines.append(f"# Segment Breakdown: {company} ({ticker})")
    total_rev = data.get("total_revenue")
    total_str = f"  |  **Total Revenue:** ${total_rev:,.0f}" if isinstance(total_rev, (int, float)) and total_rev else ""
    lines.append(f"\n**Period:** {period}  |  **Currency:** {currency}{total_str}\n")

    # Segment Revenue
    seg = data.get("segment_revenue", [])
    lines.append("## Segment Revenue\n")
    if seg:
        lines.append("| Segment | Revenue |")
        lines.append("|---------|---------|")
        for s in seg:
            rev = f"{s['revenue']:,.0f}" if isinstance(s["revenue"], (int, float)) else str(s["revenue"])
            lines.append(f"| {s['segment']} | ${rev} |")
    else:
        lines.append("*Not disclosed in this filing.*")
    lines.append("")

    # Geographic Revenue
    geo = data.get("geographic_revenue", [])
    lines.append("## Geographic Revenue\n")
    if geo:
        lines.append("| Region | Revenue |")
        lines.append("|--------|---------|")
        for g in geo:
            rev = f"{g['revenue']:,.0f}" if isinstance(g["revenue"], (int, float)) else str(g["revenue"])
            lines.append(f"| {g['region']} | ${rev} |")
    else:
        lines.append("*Not disclosed in this filing.*")
    lines.append("")

    # Disaggregated Revenue
    dis = data.get("disaggregated_revenue", [])
    lines.append("## Disaggregated Revenue\n")
    if dis:
        lines.append("| Category | Revenue |")
        lines.append("|----------|---------|")
        for d in dis:
            rev = f"{d['revenue']:,.0f}" if isinstance(d["revenue"], (int, float)) else str(d["revenue"])
            lines.append(f"| {d['category']} | ${rev} |")
    else:
        lines.append("*Not disclosed in this filing.*")
    lines.append("")

    return "\n".join(lines)


# ============================================================
# MAIN
# ============================================================
def main():
    parser = argparse.ArgumentParser(description="Extract segment breakdown from KG")
    parser.add_argument("--form-id", help="Specific formId to query (skips company picker)")
    parser.add_argument("--output", help="Output file path (without extension)")
    args = parser.parse_args()

    if args.form_id:
        with driver.session(database=NEO4J_DATABASE) as session:
            row = session.run(
                """
                MATCH (f:Form {formId: $fid})
                OPTIONAL MATCH (c:Company)-[:FILED]->(f)
                RETURN f.formId AS formId, f.formType AS formType,
                       f.fiscalYear AS fiscalYear,
                       f.fiscalQuarter AS fiscalQuarter,
                       f.periodOfReport AS periodOfReport,
                       coalesce(c.names[0], f.names[0], 'Unknown') AS company
                """,
                fid=args.form_id,
            ).single()
        if not row:
            print(f"Filing '{args.form_id}' not found in the graph.")
            sys.exit(1)
        scope = dict(row)
    else:
        scope = pick_company()

    company = scope["company"]
    form_id = scope["formId"]
    form_type = scope.get("formType", "10-K")
    print(f"\nExtracting segment breakdown for: {company} ({form_id})")

    print("\nSearching for segment/revenue chunks...")
    chunks, unit_multiplier = find_segment_chunks(form_id, form_type)

    if not chunks:
        print("No segment-related chunks found in this filing.")
        sys.exit(1)

    print(f"\nSending {len(chunks)} chunks to DeepSeek for extraction...")
    raw_json = extract_breakdown(chunks, scope, unit_multiplier=unit_multiplier)

    # Parse JSON
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        print(f"\n  ERROR: LLM returned invalid JSON: {e}")
        print(f"\n  Raw output:\n{raw_json}")
        sys.exit(1)

    # Clean out false $0 values from XBRL parsing artifacts
    data = clean_zero_values(data)

    # Move geographically-named segments to geographic_revenue
    data = reclassify_geo_segments(data)

    # Append Total Revenue entry to segment_revenue and geographic_revenue
    total_rev = data.get("total_revenue")
    if total_rev:
        if data.get("segment_revenue") is not None:
            data["segment_revenue"].append({"segment": "Total Revenue", "revenue": total_rev})
        if data.get("geographic_revenue") is not None:
            data["geographic_revenue"].append({"region": "Total Revenue", "revenue": total_rev})

    # Print JSON
    print(f"\n{'='*60}")
    print(json.dumps(data, indent=2))
    print(f"{'='*60}")

    # Print readable summary
    md_content = format_markdown(data)
    print(f"\n{md_content}")

    seg_count = len(data.get("segment_revenue", []))
    geo_count = len(data.get("geographic_revenue", []))
    dis_count = len(data.get("disaggregated_revenue", []))
    print(f"--- Summary ---")
    print(f"  Segment revenue:       {seg_count} items")
    print(f"  Geographic revenue:    {geo_count} items")
    print(f"  Disaggregated revenue: {dis_count} items")

    driver.close()


if __name__ == "__main__":
    main()

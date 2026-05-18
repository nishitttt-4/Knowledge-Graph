"""
High Value Story generator from earnings call transcripts.

Given a company name, finds the latest earnings call transcript from the
Knowledge Graph, sends it to an LLM, and produces a Reuters-style
CEO/CFO-driven article (600-900 words) in Markdown and DOCX.

Usage:
    python3 generate_story.py Apple
    python3 generate_story.py Nvidia --model gpt-4o --provider openai
    python3 generate_story.py Microsoft --provider deepseek
"""

import argparse
import os
import re
import sys
from datetime import datetime

from docx import Document
from docx.shared import Pt, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn, nsdecls
from docx.oxml import parse_xml
from dotenv import load_dotenv
from neo4j import GraphDatabase
from openai import OpenAI

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

DOWNLOADS_DIR = os.path.expanduser("~/Downloads")

driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))

PROVIDERS = {
    "openai": {
        "base_url": None,
        "api_key": OPENAI_API_KEY,
        "default_model": "gpt-4o",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "api_key": DEEPSEEK_API_KEY,
        "default_model": "deepseek-chat",
    },
}


def get_client(provider="openai"):
    cfg = PROVIDERS[provider]
    kwargs = {"api_key": cfg["api_key"]}
    if cfg["base_url"]:
        kwargs["base_url"] = cfg["base_url"]
    return OpenAI(**kwargs)


def fmt_date(iso):
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%B %-d, %Y")


# ==================================================================
# Auto-discovery: company name → latest transcript
# ==================================================================

def find_latest_transcript(company_name):
    """Find the latest earnings call transcript for the given company."""
    with driver.session(database=NEO4J_DATABASE) as s:
        rows = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType = 'Transcript'
              AND any(n IN f.names WHERE toLower(n) CONTAINS toLower($name))
            RETURN f.formId AS formId, f.formType AS formType,
                   f.fiscalYear AS fy, f.fiscalQuarter AS fq,
                   f.periodOfReport AS period, f.names AS names
            ORDER BY f.periodOfReport DESC
            LIMIT 1
            """,
            name=company_name.strip(),
        ).single()

    if not rows:
        print(f"No transcripts found for company matching '{company_name}'.")
        print("\nAvailable companies with transcripts:")
        _list_companies()
        sys.exit(1)

    print(f"Company:    {rows['names'][0]}")
    print(f"Transcript: {rows['formId']}  ({rows['fq']} FY{rows['fy']})")
    print(f"Call date:  {rows['period']}")
    print()
    return rows


def _resolve_quarter_end(company_name, fy, fq, fallback_period):
    """Resolve the true fiscal quarter-end from the matching 10-Q/10-K."""
    if not company_name or fy is None or not fq:
        return fallback_period
    with driver.session(database=NEO4J_DATABASE) as s:
        row = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType IN ['10-Q', '10-K']
              AND f.fiscalYear = $fy
              AND f.fiscalQuarter = $fq
              AND any(n IN f.names WHERE toLower(n) = toLower($company))
            RETURN f.periodOfReport AS period
            ORDER BY f.formType ASC
            LIMIT 1
            """,
            company=company_name,
            fy=fy,
            fq=fq,
        ).single()
    return row["period"] if row and row["period"] else fallback_period


def _list_companies():
    with driver.session(database=NEO4J_DATABASE) as s:
        rows = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType = 'Transcript'
            WITH f.names[0] AS name
            RETURN DISTINCT name ORDER BY name
            """
        ).data()
    for r in rows:
        print(f"  {r['name']}")


# ==================================================================
# Load transcript from graph
# ==================================================================

def load_transcript(form_id):
    with driver.session(database=NEO4J_DATABASE) as s:
        meta = s.run(
            """
            MATCH (f:Form {formId: $fid})
            RETURN f.formId AS formId, f.formType AS formType,
                   f.fiscalYear AS fy, f.fiscalQuarter AS fq,
                   f.periodOfReport AS period, f.names AS names
            """,
            fid=form_id,
        ).single()
        if not meta:
            raise RuntimeError(f"No Form found: {form_id}")

        prepared = s.run(
            """
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(:Section {item: 'prepared_remarks'})
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            RETURN ss.slug AS slug, ss.title AS title,
                   c.chunkSeqId AS seq, c.text AS text
            ORDER BY ss.slug, c.chunkSeqId
            """,
            fid=form_id,
        ).data()

        qa = s.run(
            """
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(:Section {item: 'qa'})
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            RETURN ss.slug AS slug, ss.title AS title, ss.summary AS summary,
                   c.chunkSeqId AS seq, c.text AS text
            ORDER BY ss.slug, c.chunkSeqId
            """,
            fid=form_id,
        ).data()

    prepared_blocks = {}
    for r in prepared:
        prepared_blocks.setdefault(r["title"], []).append(r["text"])
    prepared_text = "\n\n".join(
        f"### {title}\n" + "\n".join(parts)
        for title, parts in prepared_blocks.items()
    )

    qa_blocks_by_slug = {}
    for r in qa:
        b = qa_blocks_by_slug.setdefault(
            r["slug"], {"title": r["title"], "summary": r["summary"], "parts": []}
        )
        b["parts"].append(r["text"])

    qa_text_parts = []
    for slug in sorted(
        qa_blocks_by_slug.keys(),
        key=lambda s: int(s.split("-")[0][2:]) if s.startswith("qa") else 999,
    ):
        b = qa_blocks_by_slug[slug]
        qa_text_parts.append(f"### {b['title']}  ({slug})\n" + "\n".join(b["parts"]))

    fy, fq = meta["fy"], meta["fq"]
    company_name = meta["names"][0] if meta["names"] else None
    quarter_end = _resolve_quarter_end(company_name, fy, fq, meta["period"])

    return {
        "formId": form_id,
        "company": meta["names"][0],
        "fiscalYear": fy,
        "fiscalQuarter": fq,
        "periodOfReport": meta["period"],
        "quarterEndHuman": fmt_date(quarter_end),
        "prepared_text": prepared_text,
        "qa_text": "\n\n".join(qa_text_parts),
    }


# ==================================================================
# Prompt
# ==================================================================

_STORY_PROMPT = """\
You are a senior financial journalist who writes for Reuters and Bloomberg. \
Your task is to generate a High Value Story (600-900 words) from the following \
earnings call transcript (CEO/CFO commentary).

Follow these rules strictly:

1. **Headline** (MANDATORY FORMAT):
   - Must be person-centric.
   - Must include CEO's full name + company name.
   - Format: [Company Name] ([EXCHANGE:TICKER]) [DESIGNATION NAME] \
signals/highlights + key insight + earning period.
   - Example: Apple (NASDAQ:AAPL) CEO Tim Cook Signals Staggering iPhone \
Demand in Record December Quarter
   - Do NOT use company-only headlines.
   - HEADLINE MUST NOT BE MORE THAN 120 CHARACTERS.

2. **Opening Line** (VERY IMPORTANT):
   - The article MUST begin with: [Company Name] ([EXCHANGE:TICKER]) \
[DESIGNATION PERSON NAME] + key signal.
   - Do NOT start with company name alone.

3. **Identify Key Signals**:
   - Growth / slowdown
   - Strategy shift
   - Future outlook
   - Risks

4. **Write a Reuters-style article** including:
   - Lede (what happened + why it matters + investor relevance)
   - Exact CEO/CFO quotes (word-for-word from the transcript)
   - Business performance highlights (revenue, EPS, user growth, etc.)
   - Strategic focus (e.g., services, AI, quick commerce, expansion)
   - Future outlook/guidance
   - Risks/challenges (must include balance)

5. **Tone Guidelines**:
   - Neutral, factual, non-promotional. Neutral Reuters/Bloomberg-style tone.
   - No hype words unless inside direct quotes.

6. **Investor Perspective** (MANDATORY):
   - Explain why this matters for growth, margins, valuation.

7. **Focus Rule**:
   - Story must be CEO/CFO-driven (signals + interpretation).
   - Not just a summary of results.

8. **Ending**:
   - End the article with: "According to the company's earnings call transcript."

OUTPUT FORMAT:
- Return the article as clean markdown.
- Use # for the headline.
- Use **bold** for the opening line's company + person reference.
- Use > blockquote for CEO/CFO direct quotes.
- Do not include any meta-commentary or notes outside the article itself.
"""


# ==================================================================
# LLM call
# ==================================================================

def _call_llm(system, user_content, model, provider):
    client = get_client(provider)
    resp = client.chat.completions.create(
        model=model,
        temperature=0.3,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    )
    return resp.choices[0].message.content


# ==================================================================
# Generate story
# ==================================================================

def generate_story(form_id, model, provider):
    tx = load_transcript(form_id)

    user_content = (
        f"=== EARNINGS CALL TRANSCRIPT ===\n"
        f"Company: {tx['company']}  |  {tx['fiscalQuarter']} FY{tx['fiscalYear']}  "
        f"|  Quarter Ending: {tx['quarterEndHuman']}\n\n"
        f"## PREPARED REMARKS\n\n{tx['prepared_text']}\n\n"
        f"## Q&A\n\n{tx['qa_text']}"
    )

    print(
        f"Provider: {provider}   Model: {model}   "
        f"Context size: {len(user_content):,} chars "
        f"(~{len(user_content) // 4:,} tokens est.)"
    )
    print("Generating High Value Story ...")

    story = _call_llm(_STORY_PROMPT, user_content, model, provider)

    print(f"Done  ({len(story):,} chars, ~{len(story.split())} words)")
    return story, tx


# ==================================================================
# Markdown → DOCX
# ==================================================================

def story_to_docx(md_text, docx_path, company, quarter_label):
    NAVY = RGBColor(0x1F, 0x38, 0x64)
    BLUE = RGBColor(0x2E, 0x74, 0xB5)
    DARK_GRAY = RGBColor(0x40, 0x40, 0x40)
    LIGHT_GRAY = RGBColor(0x7F, 0x7F, 0x7F)

    doc = Document()

    # Styles
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.space_before = Pt(2)

    def _title(text, size, color, bold=False, align=None):
        p = doc.add_paragraph()
        run = p.add_run(text)
        run.font.size = size
        run.font.color.rgb = color
        run.bold = bold
        if align:
            p.alignment = align

    def _rich(paragraph, text):
        parts = re.split(r"(\*\*.*?\*\*)", text)
        for part in parts:
            if part.startswith("**") and part.endswith("**"):
                run = paragraph.add_run(part[2:-2])
                run.bold = True
            else:
                paragraph.add_run(part)

    # Title block
    _title("HIGH VALUE STORY", Pt(10), BLUE, bold=True,
           align=WD_ALIGN_PARAGRAPH.LEFT)
    _title(company, Pt(22), NAVY, bold=True)
    _title(quarter_label, Pt(14), DARK_GRAY)
    doc.add_paragraph()

    # Parse and render markdown
    lines = md_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]

        # Headline (H1)
        if line.startswith("# ") and not line.startswith("## "):
            p = doc.add_paragraph()
            run = p.add_run(line[2:].strip())
            run.font.size = Pt(16)
            run.font.color.rgb = NAVY
            run.bold = True
            i += 1
            continue

        # Blockquote
        if line.startswith("> "):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.5)
            run = p.add_run(line[2:].strip())
            run.font.italic = True
            run.font.color.rgb = DARK_GRAY
            i += 1
            continue

        # Regular text
        stripped = line.strip()
        if stripped:
            p = doc.add_paragraph()
            _rich(p, stripped)
        i += 1

    # Footer
    doc.add_paragraph()
    fp = doc.add_paragraph()
    run = fp.add_run(
        "Prepared for internal review. Based on the company's earnings call transcript."
    )
    run.font.size = Pt(9)
    run.font.color.rgb = LIGHT_GRAY
    run.font.italic = True

    # Margins
    for section in doc.sections:
        section.top_margin = Inches(1.0)
        section.bottom_margin = Inches(1.0)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    doc.save(docx_path)
    print(f"Wrote {docx_path}")


# ==================================================================
# Main
# ==================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Generate a High Value Story from a company's latest earnings call transcript."
    )
    parser.add_argument(
        "company",
        help="Company name (case-insensitive partial match, e.g. 'Apple', 'Nvidia')",
    )
    parser.add_argument(
        "--model", default=None,
        help="Model name (default: deepseek-chat for deepseek, gpt-4o for openai)",
    )
    parser.add_argument(
        "--provider", default="deepseek", choices=list(PROVIDERS.keys()),
        help="LLM provider: deepseek or openai (default: deepseek)",
    )
    args = parser.parse_args()

    provider = args.provider
    model = args.model or PROVIDERS[provider]["default_model"]

    # Find latest transcript
    meta = find_latest_transcript(args.company)
    company_name = meta["names"][0]
    safe_name = re.sub(r"[^a-zA-Z0-9]", "_", company_name).strip("_")
    fq, fy = meta["fq"], meta["fy"]

    # Generate story
    story_md, tx = generate_story(meta["formId"], model, provider)

    # Write markdown
    md_path = os.path.join(ROOT_DIR, f"story_{safe_name}.md")
    with open(md_path, "w") as fh:
        fh.write(story_md)
    print(f"\nWrote {md_path}  ({len(story_md):,} chars, ~{len(story_md.split())} words)")

    # Write DOCX
    quarter_label = f"{fq} FY{fy} — Quarter Ending {tx['quarterEndHuman']}"
    docx_path = os.path.join(
        DOWNLOADS_DIR,
        f"{safe_name}_{fq}FY{fy}_Story.docx",
    )
    story_to_docx(story_md, docx_path, company=company_name, quarter_label=quarter_label)

    driver.close()
    print(f"\nDone!")


if __name__ == "__main__":
    main()

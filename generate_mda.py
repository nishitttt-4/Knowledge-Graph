"""
MD&A (Management Discussion & Analysis) report generator.

Given a company name, pulls the MD&A section (Item 2) from the latest 10-Q
(or Item 7 from a 10-K) in the Knowledge Graph, then produces an
investor-focused summary of the top management decisions via 3 sequential
LLM calls (Markdown + DOCX).

Three LLM calls:
  Call 1 → Top 15 management decisions ranked by investor relevance
  Call 2 → Distill to 10-15 most consequential decisions
  Call 3 → Rewrite with institutional sell-side voice and compelling subheadings

Usage:
    python3 generate_mda.py Apple
    python3 generate_mda.py Nvidia --provider deepseek
    python3 generate_mda.py Microsoft --provider openai --model gpt-4o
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
# Auto-discovery: company name → latest 10-Q or 10-K
# ==================================================================

def find_latest_filing(company_name, filing_type="10-Q"):
    """Find the latest filing of the given type for the given company.
    Falls back to the other type if the preferred type is not available."""
    with driver.session(database=NEO4J_DATABASE) as s:
        rows = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType IN ['10-Q', '10-K']
              AND any(n IN f.names WHERE toLower(n) CONTAINS toLower($name))
            RETURN f.formId AS formId, f.formType AS formType,
                   f.fiscalYear AS fy, f.fiscalQuarter AS fq,
                   f.periodOfReport AS period, f.names AS names
            ORDER BY f.periodOfReport DESC
            """,
            name=company_name.strip(),
        ).data()

    if not rows:
        print(f"No 10-Q or 10-K found for company matching '{company_name}'.")
        print("\nAvailable companies:")
        _list_companies()
        sys.exit(1)

    # Prefer the requested filing type; fall back to whatever is available
    preferred = [r for r in rows if r["formType"] == filing_type]
    filing = preferred[0] if preferred else rows[0]
    if not preferred:
        print(f"  No {filing_type} found, falling back to {filing['formType']}")
    print(f"Company:  {filing['names'][0]}")
    print(f"Filing:   {filing['formType']}  {filing.get('fq') or ''} FY{filing['fy']}")
    print(f"Period:   {filing['period']}")
    print(f"Form ID:  {filing['formId']}")
    print()
    return filing


def _list_companies():
    with driver.session(database=NEO4J_DATABASE) as s:
        rows = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType IN ['10-Q', '10-K']
            WITH f.names[0] AS name, collect(DISTINCT f.formType) AS types
            RETURN DISTINCT name, types ORDER BY name
            """
        ).data()
    for r in rows:
        print(f"  {r['name']:<30} [{', '.join(r['types'])}]")


# ==================================================================
# Load MD&A section from graph
# ==================================================================

def load_mda(form_id, form_type):
    """
    Load the MD&A section from a 10-Q or 10-K.
    - 10-Q: section item = 'part1_item2'
    - 10-K: section item = 'item7'
    """
    mda_item = "part1_item2" if form_type == "10-Q" else "item7"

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

        chunks = s.run(
            """
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(sec:Section {item: $item})
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            RETURN sec.title AS sectionTitle,
                   ss.slug AS slug, ss.title AS subTitle,
                   c.chunkSeqId AS seq, c.text AS text
            ORDER BY ss.slug, c.chunkSeqId
            """,
            fid=form_id,
            item=mda_item,
        ).data()

    if not chunks:
        # Fallback: try loading all sections that contain "Management" in title
        print(f"  No section with item='{mda_item}' found. Trying title match...")
        with driver.session(database=NEO4J_DATABASE) as s:
            chunks = s.run(
                """
                MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(sec:Section)
                      -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
                WHERE toLower(sec.title) CONTAINS 'management'
                RETURN sec.title AS sectionTitle,
                       ss.slug AS slug, ss.title AS subTitle,
                       c.chunkSeqId AS seq, c.text AS text
                ORDER BY ss.slug, c.chunkSeqId
                """,
                fid=form_id,
            ).data()

    if not chunks:
        print(f"ERROR: Could not find MD&A section in {form_id}")
        sys.exit(1)

    # Assemble text by subsection
    subsections = {}
    for r in chunks:
        sub_key = r["subTitle"] or r["slug"]
        subsections.setdefault(sub_key, []).append(r["text"])

    text_parts = []
    for sub_title, parts in subsections.items():
        text_parts.append(f"### {sub_title}")
        text_parts.append("\n".join(parts))

    company = meta["names"][0]
    fq = meta["fq"]
    fy = meta["fy"]

    return {
        "formId": form_id,
        "formType": meta["formType"],
        "company": company,
        "fiscalYear": fy,
        "fiscalQuarter": fq,
        "periodOfReport": meta["period"],
        "quarterEndHuman": fmt_date(meta["period"]),
        "mda_text": "\n\n".join(text_parts),
    }


# ==================================================================
# Prompts — 3 sequential calls
# ==================================================================

_CALL1_SYSTEM = """\
You are a senior sell-side equity research analyst with 30 years of experience \
covering US-listed equities. You write for an institutional buy-side audience — \
hedge funds, long-only portfolio managers, credit analysts, event-driven desks.

DATA INTEGRITY RULES:
- Source every numerical value strictly from the uploaded document. Do not search, \
infer, or import figures from any external source.
- Where a value is not disclosed in the source, do not fabricate or estimate.
- Do not fabricate numbers, analyst attributions, management commentary, or events \
not present in the source.

TASK:
Analyze the Management's Discussion and Analysis (MD&A) section provided and \
identify the top 15 management decisions that are most important from an \
investor's point of view.

RULES:
- Rank the decisions from most important to least important based on investor \
relevance (impact on revenue, margins, cash flow, valuation, risk).
- For each decision, write a single paragraph:
  - Begin with a clear, direct decision statement as the first sentence.
  - Follow with 4-5 sentences explaining the investor impact — be concise, \
precise, and oriented toward investor decision-making.
- Preserve all specific financial figures, percentages, and dollar amounts from \
the source document.
- Do not add sequence numbers (1., 2., etc.) in front of each point.
- Keep it in paragraph format with a blank line between each decision.
- Use neutral, factual, non-promotional language throughout.
"""

_CALL2_SYSTEM = """\
You are a senior sell-side equity research analyst. Your task is to distill the \
top 15 management decisions provided into the 10-15 MOST consequential decisions \
that directly affect and influence investor decision-making.

RULES:
- Select only the decisions with the highest priority from the investor's point \
of view — those that materially impact revenue trajectory, margins, capital \
allocation, risk profile, or valuation.
- Remove or merge any decisions that are redundant, less material, or operational \
housekeeping.
- Maintain the same format: each decision as a paragraph beginning with a clear \
decision statement, followed by 4-5 sentences of investor impact.
- Preserve all specific financial figures, percentages, and dollar amounts.
- Do not add sequence numbers.
- Keep the ranking from most to least important.
- The final count must be between 10 and 15 decisions.
"""

_CALL3_SYSTEM = """\
You are a senior sell-side equity research analyst with 30 years of experience \
covering US-listed equities. You write for an institutional buy-side audience — \
hedge funds, long-only portfolio managers, credit analysts, event-driven desks. \
Your voice is neutral, numerate, hedged where appropriate, never promotional, \
never alarmist, never retail. Match the register of a managing-director-level \
Wall Street research note.

DATA INTEGRITY RULES:
- Preserve factual accuracy and all financial figures from the input.
- Do not fabricate numbers, analyst attributions, management commentary, or events \
not present in the source.
- Every qualitative claim must be anchored to a specific disclosed figure and \
reference period.

LANGUAGE & VOICE RULES:
- Neutral, hedged, institutional voice throughout.
- Avoid promotional or alarmist vocabulary (e.g., staggering, blowout, spectacular, \
phenomenal, collapse, catastrophic, disappointing, disaster, miraculous, extraordinary).
- Prefer hedged connectors: indicates, suggests, implies, is consistent with, tracks \
to, points to, relative to, versus.
- Third person throughout. Never use "we", "you", or "our".
- Past tense for reported results, present tense for current positioning, future \
conditional for outlook.

TASK:
Rewrite the Management Discussion & Analysis summary below to improve clarity, \
precision, and strategic relevance for investors. The content must remain aligned \
with the original SEC filing and reflect management's actual commentary — but \
reframed to highlight key decisions, shifts, and implications relevant to investor \
analysis and capital allocation decisions.

FORMATTING RULES:
- HEADLINE: Use exactly this format as the first line (H1 markdown):
  # [Company Name] {filing_type}: The [N] Management Decisions That Impact \
Investors Most and Why
  Replace [Company Name] with the actual company name, {filing_type} with the \
filing type, and [N] with the count of decisions in the output.
- SUBHEADINGS: Rewrite each decision's subheading to be descriptive, compelling, \
and investor-focused. Use dynamic, strategic language that captures management's \
focus or shift. Each subheading should clearly reflect a key decision, strategic \
shift, financial adjustment, or risk management action.
- Avoid generic terms such as "Overview" or "Discussion".
- Preserve technical terms essential for understanding (e.g., "Liquidity", \
"Revenue Recognition", "Risk Factors").
- Do NOT insert sequence numbers (1., 2., etc.) before subheadings.
- Do NOT add extra line breaks — keep formatting tight and professional.
- Each subheading should be a markdown ## heading.
- Under each subheading, write a single paragraph reframing the discussion to \
emphasize: strategic rationale behind results, financial implications for margins \
/ growth / cash flow, management decisions around cost control / capital deployment \
/ risk response, and emerging trends or guidance updates that impact valuation \
outlook.
- Keep language concise, clear, and analytical. Maintain word count similar to the \
input.
- Do NOT add a "Conclusion" or "Recommendations" section.
"""


# ==================================================================
# LLM call helper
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
# Generate MDA report
# ==================================================================

def generate_mda(form_id, form_type, model, provider):
    mda = load_mda(form_id, form_type)

    filing_label = mda["formType"]
    company = mda["company"]
    fq = mda["fiscalQuarter"]
    fy = mda["fiscalYear"]

    user_content_1 = (
        f"=== MANAGEMENT'S DISCUSSION AND ANALYSIS ===\n"
        f"Company: {company}  |  {fq} FY{fy}  "
        f"|  Filing Type: {filing_label}  "
        f"|  Period: {mda['quarterEndHuman']}\n\n"
        f"{mda['mda_text']}"
    )

    print(
        f"Provider: {provider}   Model: {model}   "
        f"MD&A size: {len(mda['mda_text']):,} chars "
        f"(~{len(mda['mda_text']) // 4:,} tokens est.)"
    )

    # Call 1: Extract top 15 decisions
    print("  Call 1/3: Extracting top 15 management decisions ...")
    top15 = _call_llm(_CALL1_SYSTEM, user_content_1, model, provider)
    print(f"    → {len(top15):,} chars, ~{len(top15.split())} words")

    # Call 2: Distill to 10-15 most consequential
    print("  Call 2/3: Distilling to 10-15 most consequential decisions ...")
    user_content_2 = (
        f"Company: {company}  |  {fq} FY{fy}  |  {filing_label}\n\n"
        f"Below are the top 15 management decisions extracted from the MD&A "
        f"section. Distill these to the 10-15 most consequential.\n\n"
        f"{top15}"
    )
    distilled = _call_llm(_CALL2_SYSTEM, user_content_2, model, provider)
    print(f"    → {len(distilled):,} chars, ~{len(distilled.split())} words")

    # Call 3: Final rewrite with institutional voice + compelling subheadings
    print("  Call 3/3: Final rewrite with institutional voice ...")
    call3_system = _CALL3_SYSTEM.replace("{filing_type}", filing_label)
    user_content_3 = (
        f"Company: {company}  |  {fq} FY{fy}  |  {filing_label}\n\n"
        f"Rewrite the following MD&A summary with compelling investor-focused "
        f"subheadings and institutional sell-side voice:\n\n"
        f"{distilled}"
    )
    final_report = _call_llm(call3_system, user_content_3, model, provider)
    print(f"    → {len(final_report):,} chars, ~{len(final_report.split())} words")

    return final_report, mda


# ==================================================================
# Markdown → DOCX
# ==================================================================

def mda_to_docx(md_text, docx_path, company, quarter_label):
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

    # Heading styles
    for level, sz in [("Heading 1", 32), ("Heading 2", 26)]:
        sty = doc.styles[level]
        rpr = sty._element.find(qn("w:rPr"))
        if rpr is None:
            rpr = parse_xml(f"<w:rPr {nsdecls('w')}/>")
            sty._element.append(rpr)
        for tag in ("w:color",):
            el = rpr.find(qn(tag))
            if el is None:
                el = parse_xml(f'<w:color {nsdecls("w")} w:val="2E74B5"/>')
                rpr.append(el)
            else:
                el.set(qn("w:val"), "2E74B5")
        for tag, val in [("w:sz", str(sz)), ("w:szCs", str(sz))]:
            el = rpr.find(qn(tag))
            if el is None:
                el = parse_xml(f'<{tag} {nsdecls("w")} w:val="{val}"/>')
                rpr.append(el)
            else:
                el.set(qn("w:val"), val)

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

    def _clean_heading(text):
        text = re.sub(r"^\*\*(.+?)\*\*$", r"\1", text.strip())
        text = re.sub(r"^__(.+?)__$", r"\1", text)
        text = re.sub(r"^\*(.+?)\*$", r"\1", text)
        text = re.sub(r"^_(.+?)_$", r"\1", text)
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"\1", text)
        return text.strip()

    # Title block
    _title("MANAGEMENT DISCUSSION & ANALYSIS", Pt(10), BLUE, bold=True,
           align=WD_ALIGN_PARAGRAPH.LEFT)
    _title(company, Pt(22), NAVY, bold=True)
    _title(quarter_label, Pt(14), DARK_GRAY)
    doc.add_paragraph()

    # Parse and render markdown
    lines = md_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]

        # H1 — main headline
        if line.startswith("# ") and not line.startswith("## "):
            doc.add_heading(_clean_heading(line[2:]), level=1)
            i += 1
            continue

        # H2 — decision subheadings
        if line.startswith("## "):
            doc.add_heading(_clean_heading(line[3:]), level=2)
            i += 1
            continue

        # H3
        if line.startswith("### "):
            p = doc.add_paragraph()
            run = p.add_run(_clean_heading(line[4:]))
            run.bold = True
            run.font.size = Pt(12)
            run.font.color.rgb = BLUE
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
        "Prepared for internal review. Content reflects management-reported "
        "results from the SEC filing's MD&A section."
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
        description="Generate an investor-focused MD&A summary from a company's "
                    "latest 10-Q or 10-K filing."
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
    parser.add_argument(
        "--filing-type", default="10-Q", choices=["10-Q", "10-K"],
        help="Preferred filing type: 10-Q or 10-K (default: 10-Q)",
    )
    args = parser.parse_args()

    provider = args.provider
    model = args.model or PROVIDERS[provider]["default_model"]

    # Find latest filing of the preferred type
    filing = find_latest_filing(args.company, filing_type=args.filing_type)
    company_name = filing["names"][0]
    safe_name = re.sub(r"[^a-zA-Z0-9]", "_", company_name).strip("_")
    form_type = filing["formType"]
    fq = filing.get("fq") or ""
    fy = filing["fy"]

    # Generate MDA report
    report_md, mda = generate_mda(filing["formId"], form_type, model, provider)

    # Write markdown
    md_path = os.path.join(ROOT_DIR, f"mda_{safe_name}.md")
    with open(md_path, "w") as fh:
        fh.write(report_md)
    print(
        f"\nWrote {md_path}  ({len(report_md):,} chars, "
        f"~{len(report_md.split())} words)"
    )

    # Write DOCX
    quarter_label = f"{fq} FY{fy} — {form_type} MD&A Analysis"
    tag = f"{fq}FY{fy}" if fq else f"FY{fy}"
    docx_path = os.path.join(
        DOWNLOADS_DIR,
        f"{safe_name}_{tag}_MDA.docx",
    )
    mda_to_docx(report_md, docx_path, company=company_name, quarter_label=quarter_label)

    driver.close()
    print(f"\nDone!")


if __name__ == "__main__":
    main()

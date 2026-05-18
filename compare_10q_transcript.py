"""
Compare a company's latest 10-Q filing with its corresponding earnings-call
transcript and produce a structured analyst report as markdown and .docx.

Pulls both Forms from the KG, retrieves all chunks, and sends them to gpt-4o
with a detailed prompt matching the user's exact report specification.

Usage:
    python3 compare_10q_transcript.py <tenq_form_id> <transcript_form_id>
    python3 compare_10q_transcript.py <tenq_form_id> <transcript_form_id> gpt-4o-mini
"""

import os
import re
import sys
from datetime import datetime

from docx import Document
from docx.shared import Pt, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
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

driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
client = OpenAI(api_key=OPENAI_API_KEY)


def fmt_date(iso):
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%B %-d, %Y")


# ------------------------------------------------------------------
# Load 10-Q content
# ------------------------------------------------------------------

def load_10q(form_id):
    """Load the full 10-Q filing: metadata + all section/subsection text."""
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
            raise RuntimeError(f"No Form found with formId={form_id}")

        chunks = s.run(
            """
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(sec:Section)
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            RETURN sec.item AS item, sec.title AS sectionTitle,
                   ss.slug AS slug, ss.title AS subTitle,
                   c.chunkSeqId AS seq, c.text AS text
            ORDER BY sec.item, ss.slug, c.chunkSeqId
            """,
            fid=form_id,
        ).data()

    fy, fq = meta["fy"], meta["fq"]
    quarter_end = meta["period"]

    # Group by section → subsection
    sections = {}
    for r in chunks:
        key = (r["item"], r["sectionTitle"])
        sub_key = r["subTitle"] or r["slug"]
        sections.setdefault(key, {}).setdefault(sub_key, []).append(r["text"])

    text_parts = []
    for (item, sec_title), subs in sections.items():
        text_parts.append(f"### {item}: {sec_title}")
        for sub_title, parts in subs.items():
            text_parts.append(f"#### {sub_title}")
            text_parts.append("\n".join(parts))

    return {
        "formId": form_id,
        "formType": meta["formType"],
        "company": meta["names"][0],
        "fiscalYear": fy,
        "fiscalQuarter": fq,
        "quarterEnd": quarter_end,
        "quarterEndHuman": fmt_date(quarter_end),
        "full_text": "\n\n".join(text_parts),
    }


# ------------------------------------------------------------------
# Load Transcript content
# ------------------------------------------------------------------

def load_transcript(form_id):
    """Load the full earnings-call transcript: prepared remarks + Q&A."""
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
            raise RuntimeError(f"No Form found with formId={form_id}")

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

    fy, fq = meta["fy"], meta["fq"]
    quarter_end = meta["period"]

    # Build prepared remarks text
    prepared_blocks = {}
    for r in prepared:
        prepared_blocks.setdefault(r["title"], []).append(r["text"])
    prepared_text = "\n\n".join(
        f"### {title}\n" + "\n".join(parts) for title, parts in prepared_blocks.items()
    )

    # Build Q&A text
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

    return {
        "formId": form_id,
        "formType": meta["formType"],
        "company": meta["names"][0],
        "fiscalYear": fy,
        "fiscalQuarter": fq,
        "quarterEnd": quarter_end,
        "quarterEndHuman": fmt_date(quarter_end),
        "prepared_text": prepared_text,
        "qa_text": "\n\n".join(qa_text_parts),
    }


# ------------------------------------------------------------------
# Report generation
# ------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a senior buy-side equity analyst producing a research note that compares a \
company's latest 10-Q filing with its corresponding earnings-call transcript for the \
SAME quarter.

ABSOLUTE RULES
- Use ONLY the numeric values present in the provided documents. Do not invent or \
look up figures from any external source. If a value is not explicitly stated in the \
documents, leave the cell/field BLANK — do NOT write "zero", "0", "NA", "N/A", or "-".
- No recommendations, no conclusion section, no disclaimers.
- Total length: target 1000–1200 words. Count yourself; trim aggressively.
- Every sub-heading must be answered in BULLET POINTS, not paragraphs. Each bullet \
must be a single short sentence — precise, accurate, and direct.
- Each bullet MUST start with a bold label (2-4 words) followed by a colon and the \
explanation. Format: **Label:** explanation sentence. Example: \
**Revenue Growth:** Total revenue reached $143.8 billion, up 4% year-over-year.
- Bold all key numerical values within bullet text using **...**. Example: \
Revenue surged to **$143.8 billion** in Q1 FY2026.
- Use GitHub-flavoured markdown tables where requested. Add a brief one-sentence \
explanation directly under each table.
- Present financial or operational data in tabular format wherever applicable.
- Maintain clean and consistent formatting throughout.
- The date in the headline is the quarter ending date, NOT the filing date or press \
release date.

EXACT DOCUMENT STRUCTURE (use these headings verbatim, in this order):

# Quarter Ending {quarter_end_date} 10-Q vs. Earnings Call Analysis

## Highlights
- 6-8 bullets covering the most investor-critical differences, gaps, and key \
takeaways between the 10-Q and the earnings call. Each bullet must be a short, \
precise, single-line sentence that is accurate and direct. Focus on factors most \
important to investors: revenue, margins, guidance, risks, segment performance, \
strategic shifts, capital allocation. Bold all key figures.

## Changes in Tone
- EXACTLY 10 or more detailed bullets. Each bullet starts with a bold label and \
is 2-3 sentences explaining a specific change in tone between the 10-Q language \
and the earnings call discussion.
- Cover: Does management sound more confident or cautious? Do analysts sound more \
confident in forward earnings or are they using more hedging language? Are there \
tonal shifts on specific topics (growth outlook, risk appetite, guidance specificity, \
competitive positioning, macro concerns)?
- Name speakers (CEO, CFO) and specific analysts where relevant.

## Management's Discussion Points in 10-Q
- Bullet list of ALL topics and issues emphasised by management in the 10-Q filing \
(financial performance, risks, business segments, forward-looking statements, \
regulatory matters, capital allocation, etc.).
- Include ONLY points that are UNIQUE to the 10-Q and NOT repeated in the earnings \
call analysts' discussion. If a point is common to both, place it in the "Common \
Discussion Topics" section instead.

## Analysts' Discussion Points on Earnings Call
- Bullet list of ALL areas of focus from analysts' questions during the earnings call \
(concerns, clarifications, strategic direction, segment performance, etc.).
- Include ONLY points that are UNIQUE to the analysts' discussion and NOT repeated in \
the 10-Q management discussion. If a point is common to both, place it in the \
"Common Discussion Topics" section instead.

## Common Discussion Topics
- Bullet list of topics that BOTH management emphasised in the 10-Q AND analysts \
focused on during the earnings call.
- For each common topic, present a single merged bullet reflecting the point of view \
of BOTH management and analysts — do NOT repeat the same content in the separate \
management and analyst sections above.

## Comparison of Management Focus vs Analyst Focus
| Topic | Management Focus (10-Q) | Analyst Focus (Earnings Call) | Gap / Delta |
|---|---|---|---|
Produce a table highlighting ALL differences or gaps between what management \
emphasised in the 10-Q and what analysts primarily questioned in the earnings call. \
Cover all major themes. Fill each cell with specific phrases or figures from the \
documents. Leave cells blank if a value is unavailable. Follow the table with a brief \
one-sentence explanation of the overall pattern.

## Investor Insights
- 6-8 bullets with decision-useful observations and considerations that would be \
helpful to an investor. Single sentences, no hedging, no recommendations.

Remember: no recommendations, no conclusion, bullets everywhere except tables, \
target 1000-1200 words total, clean and consistent formatting.
"""


# ------------------------------------------------------------------
# LLM call & response parsing
# ------------------------------------------------------------------

def run(tenq_form_id, transcript_form_id, model="gpt-4o"):
    tenq = load_10q(tenq_form_id)
    transcript = load_transcript(transcript_form_id)

    system = SYSTEM_PROMPT.format(quarter_end_date=tenq["quarterEndHuman"])

    user_content = (
        f"=== DOCUMENT A: 10-Q FILING ===\n"
        f"Company: {tenq['company']}  |  {tenq['fiscalQuarter']} FY{tenq['fiscalYear']}  "
        f"|  Quarter Ending: {tenq['quarterEndHuman']}\n\n"
        f"{tenq['full_text']}\n\n\n"
        f"=== DOCUMENT B: EARNINGS CALL TRANSCRIPT ===\n"
        f"Company: {transcript['company']}  |  {transcript['fiscalQuarter']} FY{transcript['fiscalYear']}  "
        f"|  Quarter Ending: {transcript['quarterEndHuman']}\n\n"
        f"## PREPARED REMARKS\n\n{transcript['prepared_text']}\n\n"
        f"## Q&A\n\n{transcript['qa_text']}\n\n\n"
        f"Produce the comparative report now, following the structure above exactly."
    )

    print(
        f"Model: {model}   Context size: {len(user_content):,} chars "
        f"(~{len(user_content) // 4:,} tokens est.)"
    )

    resp = client.chat.completions.create(
        model=model,
        temperature=0.3,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    )

    return resp.choices[0].message.content, tenq


# ------------------------------------------------------------------
# DOCX builder (integrated from md_to_docx.py)
# ------------------------------------------------------------------

# Colours matching the reference doc
_DOCX_NAVY = RGBColor(0x1F, 0x38, 0x64)
_DOCX_BLUE = RGBColor(0x2E, 0x74, 0xB5)
_DOCX_DARK_GRAY = RGBColor(0x40, 0x40, 0x40)
_DOCX_MID_GRAY = RGBColor(0x59, 0x59, 0x59)
_DOCX_LIGHT_GRAY = RGBColor(0x7F, 0x7F, 0x7F)
_DOCX_WHITE = RGBColor(0xFF, 0xFF, 0xFF)
_ALT_ROW_FILL = "F2F2F2"
_HEADER_FILL = "1F3864"


def _set_style_rpr(rpr, color, sz):
    color_el = rpr.find(qn("w:color"))
    if color_el is None:
        color_el = parse_xml(f'<w:color {nsdecls("w")} w:val="{color}"/>')
        rpr.append(color_el)
    else:
        color_el.set(qn("w:val"), color)
    for tag in ("w:sz", "w:szCs"):
        el = rpr.find(qn(tag))
        if el is None:
            el = parse_xml(f'<{tag} {nsdecls("w")} w:val="{sz}"/>')
            rpr.append(el)
        else:
            el.set(qn("w:val"), str(sz))


def _add_styled_para(doc, text, size, color, bold=False, align=None):
    p = doc.add_paragraph()
    run = p.add_run(text)
    run.font.size = size
    run.font.color.rgb = color
    run.bold = bold
    if align is not None:
        p.alignment = align
    return p


def _set_bullet(paragraph):
    pPr = paragraph._element.get_or_add_pPr()
    numPr = parse_xml(
        f'<w:numPr {nsdecls("w")}>'
        f'  <w:ilvl w:val="0"/>'
        f'  <w:numId w:val="1"/>'
        f'</w:numPr>'
    )
    pPr.append(numPr)


def _add_rich_text(paragraph, text):
    parts = re.split(r"(\*\*.*?\*\*)", text)
    for part in parts:
        if part.startswith("**") and part.endswith("**"):
            run = paragraph.add_run(part[2:-2])
            run.bold = True
        else:
            paragraph.add_run(part)


def _shade_cell(cell, fill_color):
    tc = cell._element
    tcPr = tc.find(qn("w:tcPr"))
    if tcPr is None:
        tcPr = parse_xml(f"<w:tcPr {nsdecls('w')}/>")
        tc.insert(0, tcPr)
    shading = parse_xml(
        f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="{fill_color}"/>'
    )
    tcPr.append(shading)


def _set_table_borders(table):
    tbl = table._element
    tblPr = tbl.find(qn("w:tblPr"))
    if tblPr is None:
        tblPr = parse_xml(f"<w:tblPr {nsdecls('w')}/>")
        tbl.insert(0, tblPr)
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        f'  <w:top w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
        f'  <w:left w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
        f'  <w:bottom w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
        f'  <w:right w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
        f'  <w:insideH w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
        f'  <w:insideV w:val="single" w:sz="4" w:space="0" w:color="BFBFBF"/>'
        f'</w:tblBorders>'
    )
    tblPr.append(borders)


def _add_table(doc, table_lines):
    rows = []
    for tl in table_lines:
        cells = [c.strip() for c in tl.strip("|").split("|")]
        if all(re.match(r"^:?-+:?$", c) for c in cells):
            continue
        rows.append(cells)
    if not rows:
        return
    n_cols = len(rows[0])
    table = doc.add_table(rows=len(rows), cols=n_cols)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    total_width = Inches(6.5)
    col_width = total_width // n_cols
    for col in table.columns:
        for cell in col.cells:
            cell.width = col_width
    for ri, row_data in enumerate(rows):
        for ci, cell_text in enumerate(row_data):
            if ci >= n_cols:
                continue
            cell = table.cell(ri, ci)
            cell.text = ""
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(2)
            run = p.add_run(cell_text)
            run.font.size = Pt(10)
            run.font.name = "Calibri"
            if ri == 0:
                run.bold = True
                run.font.color.rgb = _DOCX_WHITE
                _shade_cell(cell, _HEADER_FILL)
            else:
                run.bold = (ci == 0)
                if ri % 2 == 0:
                    _shade_cell(cell, _ALT_ROW_FILL)
    _set_table_borders(table)
    doc.add_paragraph()


def build_docx(md_text, docx_path, company, subtitle, quarter_dates):
    """Build a .docx from markdown text."""
    lines = md_text.split("\n")
    doc = Document()

    # Styles
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.space_before = Pt(2)

    h1_style = doc.styles["Heading 1"]
    h1_rpr = h1_style._element.find(qn("w:rPr"))
    if h1_rpr is None:
        h1_rpr = parse_xml(f"<w:rPr {nsdecls('w')}/>")
        h1_style._element.append(h1_rpr)
    _set_style_rpr(h1_rpr, color="2E74B5", sz=32)

    h2_style = doc.styles["Heading 2"]
    h2_rpr = h2_style._element.find(qn("w:rPr"))
    if h2_rpr is None:
        h2_rpr = parse_xml(f"<w:rPr {nsdecls('w')}/>")
        h2_style._element.append(h2_rpr)
    _set_style_rpr(h2_rpr, color="2E74B5", sz=26)

    # Title block
    _add_styled_para(doc, "EARNINGS CALL ANALYSIS", Pt(10), _DOCX_BLUE, bold=True,
                     align=WD_ALIGN_PARAGRAPH.LEFT)
    _add_styled_para(doc, company, Pt(22), _DOCX_NAVY, bold=True)
    _add_styled_para(doc, subtitle, Pt(14), _DOCX_DARK_GRAY)
    _add_styled_para(doc, quarter_dates, Pt(10), _DOCX_MID_GRAY)
    doc.add_paragraph()

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()

        # Skip the markdown H1 title — we have the title block
        if line.startswith("# ") and not line.startswith("## "):
            i += 1
            continue

        # Heading 2 → Word Heading 1
        if line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=1)
            i += 1
            continue

        # Heading 3 → Word Heading 2
        if line.startswith("### "):
            doc.add_heading(line[4:].strip(), level=2)
            i += 1
            continue

        # Table block
        if line.startswith("|"):
            table_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            _add_table(doc, table_lines)
            continue

        # Bullet point
        if line.startswith("- "):
            text = line[2:].strip()
            p = doc.add_paragraph(style="List Paragraph")
            _set_bullet(p)
            _add_rich_text(p, text)
            i += 1
            continue

        # Plain text
        stripped = line.strip()
        if stripped:
            p = doc.add_paragraph()
            _add_rich_text(p, stripped)
        i += 1

    # Footer
    doc.add_paragraph()
    fp = doc.add_paragraph()
    run = fp.add_run(
        "Prepared for internal review. Figures reflect management-reported results "
        "from the respective filings and earnings call."
    )
    run.font.size = Pt(9)
    run.font.color.rgb = _DOCX_LIGHT_GRAY
    run.font.italic = True

    # Page margins
    for section in doc.sections:
        section.top_margin = Inches(1.0)
        section.bottom_margin = Inches(1.0)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    doc.save(docx_path)
    print(f"Wrote {docx_path}")


# ------------------------------------------------------------------
# Main
# ------------------------------------------------------------------

def main():
    if len(sys.argv) < 3:
        print(
            "Usage: python3 compare_10q_transcript.py <tenq_form_id> "
            "<transcript_form_id> [model]\n"
            "\nExample:\n"
            "  python3 compare_10q_transcript.py apple-10q-2025-12-27 "
            "apple-transcript-q1-2026\n"
            "  python3 compare_10q_transcript.py nvidia-10q-2025-10-26 "
            "nvidia-transcript-q3-2026 gpt-4o-mini"
        )
        sys.exit(1)

    tenq_id = sys.argv[1]
    transcript_id = sys.argv[2]
    model = sys.argv[3] if len(sys.argv) > 3 else "gpt-4o"

    # Generate report
    raw_text, tenq_meta = run(tenq_id, transcript_id, model=model)

    company = tenq_meta["company"]
    fy = tenq_meta["fiscalYear"]
    fq = tenq_meta["fiscalQuarter"]
    quarter_end_human = tenq_meta["quarterEndHuman"]

    # Save markdown
    safe_company = re.sub(r"[^a-zA-Z0-9]", "_", company)
    suffix = "" if model == "gpt-4o" else f"_{model.replace('-', '_')}"
    out_md = os.path.join(ROOT_DIR, f"10q_vs_transcript_{safe_company}{suffix}.md")
    with open(out_md, "w") as fh:
        fh.write(raw_text)
    print(f"\nWrote {out_md}  ({len(raw_text):,} chars, ~{len(raw_text.split())} words)")

    # Build docx
    out_docx = os.path.join(
        "/Users/nishit/Downloads",
        f"10q_vs_transcript_{safe_company}{suffix}.docx",
    )
    build_docx(
        raw_text,
        out_docx,
        company=company,
        subtitle=f"{fq} FY{fy} — 10-Q vs. Earnings Call Analysis",
        quarter_dates=f"Quarter ending {quarter_end_human}",
    )

    driver.close()


if __name__ == "__main__":
    main()

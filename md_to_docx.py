"""
Convert the 10Q-vs-Transcript markdown report to a professionally formatted DOCX
matching the reference Apple_Q4FY25_vs_Q1FY26_Earnings_Comparison.docx style.
"""

import re
import sys
from docx import Document
from docx.shared import Pt, Inches, RGBColor, Emu
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn, nsdecls
from docx.oxml import parse_xml


# -- Colours matching the reference doc --
NAVY = RGBColor(0x1F, 0x38, 0x64)
BLUE = RGBColor(0x2E, 0x74, 0xB5)  # headings
DARK_GRAY = RGBColor(0x40, 0x40, 0x40)
MID_GRAY = RGBColor(0x59, 0x59, 0x59)
LIGHT_GRAY = RGBColor(0x7F, 0x7F, 0x7F)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
ALT_ROW_FILL = "F2F2F2"
HEADER_FILL = "1F3864"


def build_docx(md_path, docx_path, company="Apple Inc.",
               subtitle="Q1 FY2026 — 10-Q vs. Earnings Call Analysis",
               quarter_dates="Quarter ending December 27, 2025"):
    with open(md_path, "r") as f:
        lines = f.readlines()

    doc = Document()

    # -- Modify built-in styles --
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.space_before = Pt(2)

    # Heading 1 style: blue, 16pt
    h1_style = doc.styles["Heading 1"]
    h1_rpr = h1_style._element.find(qn("w:rPr"))
    if h1_rpr is None:
        h1_rpr = parse_xml(f"<w:rPr {nsdecls('w')}/>")
        h1_style._element.append(h1_rpr)
    _set_style_rpr(h1_rpr, color="2E74B5", sz=32)

    # Heading 2 style: blue, 13pt
    h2_style = doc.styles["Heading 2"]
    h2_rpr = h2_style._element.find(qn("w:rPr"))
    if h2_rpr is None:
        h2_rpr = parse_xml(f"<w:rPr {nsdecls('w')}/>")
        h2_style._element.append(h2_rpr)
    _set_style_rpr(h2_rpr, color="2E74B5", sz=26)

    # ============================================================
    # Title block (4 lines, matching reference)
    # ============================================================
    _add_styled_para(doc, "EARNINGS CALL ANALYSIS", Pt(10), BLUE, bold=True,
                     align=WD_ALIGN_PARAGRAPH.LEFT)
    _add_styled_para(doc, company, Pt(22), NAVY, bold=True)
    _add_styled_para(doc, subtitle, Pt(14), DARK_GRAY)
    _add_styled_para(doc, quarter_dates, Pt(10), MID_GRAY)
    doc.add_paragraph()  # spacer

    # ============================================================
    # Parse markdown body
    # ============================================================
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\n")

        # Skip the markdown H1 title — we already have the title block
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
            # Set bullet via numbering XML
            _set_bullet(p)
            _add_rich_text(p, text)
            i += 1
            continue

        # Plain text (table explanations, etc.)
        stripped = line.strip()
        if stripped:
            p = doc.add_paragraph()
            _add_rich_text(p, stripped)
        i += 1

    # ============================================================
    # Footer line
    # ============================================================
    doc.add_paragraph()
    fp = doc.add_paragraph()
    run = fp.add_run(
        "Prepared for internal review. Figures reflect management-reported results "
        "from the respective filings and earnings call."
    )
    run.font.size = Pt(9)
    run.font.color.rgb = LIGHT_GRAY
    run.font.italic = True

    # ============================================================
    # Page margins
    # ============================================================
    for section in doc.sections:
        section.top_margin = Inches(1.0)
        section.bottom_margin = Inches(1.0)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    doc.save(docx_path)
    print(f"Wrote {docx_path}")


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _set_style_rpr(rpr, color, sz):
    """Set color and size on a style's rPr element."""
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
    """Apply a bullet list format to a paragraph."""
    pPr = paragraph._element.get_or_add_pPr()
    numPr = parse_xml(
        f'<w:numPr {nsdecls("w")}>'
        f'  <w:ilvl w:val="0"/>'
        f'  <w:numId w:val="1"/>'
        f'</w:numPr>'
    )
    pPr.append(numPr)


def _add_table(doc, table_lines):
    """Parse markdown table lines and create a styled Word table."""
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

    # Set preferred column widths (distribute evenly)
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
                # Header row: navy background, white bold text
                run.bold = True
                run.font.color.rgb = WHITE
                _shade_cell(cell, HEADER_FILL)
            else:
                run.bold = (ci == 0)  # bold first column (topic names)
                # Alternate row shading
                if ri % 2 == 0:
                    _shade_cell(cell, ALT_ROW_FILL)

    # Remove default table borders, add subtle ones
    _set_table_borders(table)
    doc.add_paragraph()  # spacing after table


def _shade_cell(cell, fill_color):
    """Apply background shading to a table cell."""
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
    """Set subtle borders on the table."""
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


def _add_rich_text(paragraph, text):
    """Handle **bold** markdown within a paragraph."""
    parts = re.split(r"(\*\*.*?\*\*)", text)
    for part in parts:
        if part.startswith("**") and part.endswith("**"):
            run = paragraph.add_run(part[2:-2])
            run.bold = True
        else:
            paragraph.add_run(part)


# ------------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------------

if __name__ == "__main__":
    md_file = sys.argv[1] if len(sys.argv) > 1 else "10q_vs_transcript.md"
    docx_file = sys.argv[2] if len(sys.argv) > 2 else "/Users/nishit/Downloads/10q_vs_transcript.docx"

    # Extract metadata from the markdown title line to populate the title block
    company = "Apple Inc."
    subtitle = "Q1 FY2026 — 10-Q vs. Earnings Call Analysis"
    quarter_dates = "Quarter ending December 27, 2025"

    # Try to parse from the first H1 line
    with open(md_file, "r") as f:
        for line in f:
            if line.startswith("# "):
                title = line[2:].strip()
                # e.g. "Quarter Ending December 27, 2025 10-Q vs. Earnings Call Analysis"
                m = re.match(r"Quarter Ending (.+?) 10-Q", title)
                if m:
                    quarter_dates = f"Quarter ending {m.group(1)}"
                break

    build_docx(md_file, docx_file, company=company, subtitle=subtitle,
               quarter_dates=quarter_dates)

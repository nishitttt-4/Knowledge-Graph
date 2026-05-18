"""
Fetch and parse Apple Inc's 10-Q filing from a local PDF.
Outputs a JSON file in the format expected by build_kg.py's 10-Q pipeline.

Item keys are namespaced by Part to avoid collisions with 10-K item keys:
  part1_item1..part1_item4, part2_item1, part2_item1a, part2_item2..part2_item6
"""

import json
import os
import re

from pypdf import PdfReader

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
PDF_FILE = os.path.join(ROOT_DIR, "apple_10Q.pdf")
OUTPUT_DIR = os.path.join(ROOT_DIR, "data", "apple", "form10q")

CIK = "320193"
CUSIP6 = "037833"
NAMES = ["APPLE INC"]
SOURCE = "apple_10Q.pdf (local)"

ALL_ITEM_KEYS = [
    "part1_item1", "part1_item2", "part1_item3", "part1_item4",
    "part2_item1", "part2_item1a",
    "part2_item2", "part2_item3", "part2_item4", "part2_item5", "part2_item6",
]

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

# Per-part item sequences (order matters for content extraction)
PART1_ITEMS = ["part1_item1", "part1_item2", "part1_item3", "part1_item4"]
PART2_ITEMS = [
    "part2_item1", "part2_item1a", "part2_item2", "part2_item3",
    "part2_item4", "part2_item5", "part2_item6",
]

# Regex for matching an "Item N." heading within a given part.
# Uses negative lookaheads to ensure "Item 1" does not match "Item 1A" or "Item 10"
# and that the marker sits at line start (after newline or start-of-string).
def _item_start_re(item_suffix):
    # item_suffix examples: "1", "1a", "2"
    if item_suffix.isalpha() or len(item_suffix) == 1:
        # match "Item 1." but not "Item 1A" or "Item 10"
        return re.compile(
            r"(?:(?<=\n)|^)\s*Item\s*" + item_suffix + r"(?![a-z0-9])[\.\s]",
            re.IGNORECASE,
        )
    # e.g. "1a"
    return re.compile(
        r"(?:(?<=\n)|^)\s*Item\s*" + item_suffix + r"[\.\s]",
        re.IGNORECASE,
    )


ITEM_SUFFIX_MAP = {
    "part1_item1": "1",   "part1_item2": "2",   "part1_item3": "3",   "part1_item4": "4",
    "part2_item1": "1",   "part2_item1a": "1a",
    "part2_item2": "2",   "part2_item3": "3",   "part2_item4": "4",
    "part2_item5": "5",   "part2_item6": "6",
}


# Page footer like "Apple Inc. | Q1 2026 Form 10-Q | 12"
_PAGE_FOOTER_RE = re.compile(
    r"Apple Inc\.\s*\|\s*Q\d\s*\d{4}\s*Form\s*10-Q\s*\|\s*\d+",
    re.IGNORECASE,
)

# Strip standalone page numbers and stray Part/Item header repeats
_STRIP_HEADER_LINES = [
    re.compile(r"(?m)^\s*PART\s+[IV]+\s*(?:[—\-–]\s*[A-Z ]+)?\s*$"),
    re.compile(r"(?m)^\s*\d{1,3}\s*$"),
]


def clean_text(text):
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)
    return text.strip()


def extract_pdf_text(pdf_path):
    """Extract text from every page, skipping the TABLE OF CONTENTS page."""
    reader = PdfReader(pdf_path)
    print(f"  PDF pages: {len(reader.pages)}")

    pages_text = []
    for i, page in enumerate(reader.pages):
        page_text = page.extract_text() or ""
        if "TABLE OF CONTENTS" in page_text.upper():
            print(f"  Skipping TOC page {i + 1}")
            continue
        page_text = _PAGE_FOOTER_RE.sub("", page_text)
        pages_text.append(page_text)

    full_text = "\n".join(pages_text)
    # Normalize some unicode artifacts common in SEC PDFs
    full_text = full_text.replace("\u2019", "'").replace("\u2018", "'")
    full_text = full_text.replace("\u201c", '"').replace("\u201d", '"')
    full_text = full_text.replace("\u2014", "-").replace("\u2013", "-")
    return full_text


def find_part_boundaries(text):
    """Return (part1_start, part2_start, end) positions in the text."""
    part1_re = re.compile(r"PART\s+I(?![IV])\s*[—\-–]?\s*FINANCIAL", re.IGNORECASE)
    part2_re = re.compile(r"PART\s+II\s*[—\-–]?\s*OTHER", re.IGNORECASE)

    part1_matches = [m.start() for m in part1_re.finditer(text)]
    part2_matches = [m.start() for m in part2_re.finditer(text)]

    if not part1_matches:
        raise RuntimeError("Could not locate PART I marker in 10-Q text")
    if not part2_matches:
        raise RuntimeError("Could not locate PART II marker in 10-Q text")

    return part1_matches[0], part2_matches[0], len(text)


def extract_items_in_range(text, range_start, range_end, item_keys):
    """Scan item markers within [range_start, range_end] and return {key: content}."""
    positions = {}
    for key in item_keys:
        suffix = ITEM_SUFFIX_MAP[key]
        pattern = _item_start_re(suffix)
        # Find the first match inside the range
        match = None
        for m in pattern.finditer(text, range_start, range_end):
            match = m
            break
        if match is None:
            print(f"  WARNING: could not find marker for {key}")
            continue
        positions[key] = match.start()

    # Sort by position and slice
    sorted_items = sorted(positions.items(), key=lambda kv: kv[1])
    sections = {}
    for i, (key, start_pos) in enumerate(sorted_items):
        end_pos = sorted_items[i + 1][1] if i + 1 < len(sorted_items) else range_end
        sections[key] = clean_text(text[start_pos:end_pos])
    return sections


def extract_sections(text):
    """Split 10-Q text into namespaced item sections."""
    part1_start, part2_start, end = find_part_boundaries(text)
    print(f"  Part I starts at char {part1_start}, Part II at {part2_start}, end at {end}")

    part1 = extract_items_in_range(text, part1_start, part2_start, PART1_ITEMS)
    part2 = extract_items_in_range(text, part2_start, end, PART2_ITEMS)

    sections = {k: "" for k in ALL_ITEM_KEYS}
    sections.update(part1)
    sections.update(part2)
    return sections


def extract_metadata(text):
    """Pull period end, fiscal quarter, fiscal year, and filing date from the PDF text."""
    period_match = re.search(
        r"For the quarterly period ended\s+([A-Za-z]+\s+\d{1,2},\s*\d{4})",
        text,
        re.IGNORECASE,
    )
    period_raw = period_match.group(1) if period_match else ""

    # Extract Q# YYYY from the page footer captured before stripping (re-scan raw)
    # e.g. "Q1 2026 Form 10-Q"
    fq_match = re.search(r"Q(\d)\s*(\d{4})\s*Form\s*10-Q", text, re.IGNORECASE)
    fiscal_quarter = f"Q{fq_match.group(1)}" if fq_match else ""
    fiscal_year = int(fq_match.group(2)) if fq_match else None

    # Filing date from the "Date: Month D, YYYY" on the final certification
    date_matches = re.findall(
        r"Date:\s*([A-Za-z]+\s+\d{1,2},\s*\d{4})", text
    )
    filing_date_raw = date_matches[-1] if date_matches else ""

    # Convert "December 27, 2025" -> "2025-12-27"
    def normalize(d):
        if not d:
            return ""
        try:
            from datetime import datetime
            return datetime.strptime(d, "%B %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            return d

    return {
        "periodOfReport": normalize(period_raw),
        "fiscalQuarter": fiscal_quarter,
        "fiscalYear": fiscal_year,
        "filingDate": normalize(filing_date_raw),
    }


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    print(f"Reading PDF: {PDF_FILE}")
    full_text = extract_pdf_text(PDF_FILE)
    print(f"  Total extracted text: {len(full_text)} characters")

    # Metadata (run before footer stripping reduces Q# info — the footer
    # appears in the raw text but we already stripped it; re-scan first page)
    reader = PdfReader(PDF_FILE)
    raw_first_pages = "\n".join(
        (p.extract_text() or "") for p in reader.pages[:5]
    )
    # Concatenate raw + clean text so fiscalQuarter/filingDate can be found in either
    meta_source = raw_first_pages + "\n" + (reader.pages[-1].extract_text() or "")
    meta = extract_metadata(meta_source)
    print(f"  Metadata: {meta}")

    if not meta["periodOfReport"]:
        raise RuntimeError("Failed to extract periodOfReport from PDF")

    print("\nExtracting sections...")
    sections = extract_sections(full_text)
    for key in ALL_ITEM_KEYS:
        n = len(sections[key])
        marker = "" if n > 0 else " (EMPTY)"
        print(f"  {key}: {n} chars{marker}")

    form_id = f"apple-10q-{meta['periodOfReport']}"  # e.g. apple-10q-2025-12-27

    result = {key: sections[key] for key in ALL_ITEM_KEYS}
    result.update({
        "formType": "10-Q",
        "formId": form_id,
        "cik": CIK,
        "cusip6": CUSIP6,
        "cusip": ["037833100"],
        "names": NAMES,
        "source": SOURCE,
        "periodOfReport": meta["periodOfReport"],
        "fiscalQuarter": meta["fiscalQuarter"],
        "fiscalYear": meta["fiscalYear"],
        "fiscalYearEnd": "",  # not applicable for 10-Q
        "filingDate": meta["filingDate"],
    })

    total = sum(len(result[k]) for k in ALL_ITEM_KEYS)
    print(f"\nTotal section text: {total} characters")
    if total < 1000:
        raise RuntimeError("Very little text extracted - parser may have failed")

    output_file = os.path.join(OUTPUT_DIR, f"{form_id}.json")
    with open(output_file, "w") as f:
        json.dump(result, f, indent=2)
    print(f"\nSaved to {output_file}")


if __name__ == "__main__":
    main()

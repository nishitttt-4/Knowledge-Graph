"""
Generic 10-Q fetcher for any SEC-filing company.

Fetches a 10-Q filing from SEC EDGAR HTML, parses PART I (items 1-4) and
PART II (items 1-6), and outputs a JSON file ready for KG ingestion.

Usage:
    .venv/bin/python fetch_10q.py \
        --cik 789019 \
        --accession 0001193125-26-027207 \
        --ticker msft \
        --name "MICROSOFT CORP" \
        --cusip6 594918 \
        --fiscal-year 2026 \
        --fiscal-quarter Q2 \
        --output-dir data/microsoft
"""

import argparse
import json
import os
import re
import time

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "NishitResearch nishit@example.com",
    "Accept-Encoding": "gzip, deflate",
}

# 10-Q item keys (Part-namespaced)
ALL_10Q_ITEMS = [
    "part1_item1", "part1_item2", "part1_item3", "part1_item4",
    "part2_item1", "part2_item1a", "part2_item2", "part2_item3",
    "part2_item4", "part2_item5", "part2_item6",
]

# Regex patterns for 10-Q section boundaries
# Pattern: (start_pattern, end_pattern)
SECTION_PATTERNS_10Q = {
    "part1_item1": (
        re.compile(r"(?:PART\s+I\s+.{0,50})?ITEM\s*1(?!\d|[a-z])[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*2(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part1_item2": (
        re.compile(r"ITEM\s*2(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*3(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part1_item3": (
        re.compile(r"ITEM\s*3(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*4(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part1_item4": (
        re.compile(r"ITEM\s*4(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"PART\s+II|ITEM\s*1(?!\d|[a-z])[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item1": (
        re.compile(r"PART\s+II\s+.{0,50}ITEM\s*1(?!\d|[a-z])[\.\s\u2014\u2013\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*1\s*A[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item1a": (
        re.compile(r"ITEM\s*1\s*A[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*2(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item2": (
        re.compile(r"ITEM\s*2(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*3(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item3": (
        re.compile(r"ITEM\s*3(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*4(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item4": (
        re.compile(r"ITEM\s*4(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*5(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item5": (
        re.compile(r"ITEM\s*5(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"ITEM\s*6(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
    ),
    "part2_item6": (
        re.compile(r"ITEM\s*6(?!\d)[\.\s\u2014\u2013—–-]", re.IGNORECASE),
        re.compile(r"SIGNATURES?\s", re.IGNORECASE),
    ),
}


def fetch_url(url):
    print(f"  Fetching {url[:90]}...")
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    time.sleep(0.2)
    return resp.text


def clean_text(text):
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _skip_toc(text):
    """
    Skip past the Table of Contents in SEC filing text.
    TOC entries look like: 'Item 2.\\nTitle\\n30\\n' (title case + page number).
    Content headers look like: 'ITEM 2. TITLE IN ALL CAPS'.
    Returns the position after the TOC, or 0 if no TOC detected.
    """
    # Look for the first uppercase ITEM header (content, not TOC)
    m = re.search(r"ITEM\s+1[.\s]", text)
    if m and m.start() > 1000:
        # There's a TOC before this — check if there's a page-header pattern
        # before the first real ITEM
        return m.start()
    return 0


def extract_10q_sections(html_content):
    """
    Parse 10-Q HTML into PART I / PART II sections.

    Strategy: find PART I and PART II boundaries using uppercase content
    headers (case-sensitive), then parse items within each part.
    SEC filings use uppercase 'ITEM' for content headers and title-case
    'Item' for TOC entries and page headers.
    """
    soup = BeautifulSoup(html_content, "html.parser")

    # Unwrap inline XBRL tags so their numeric content survives get_text().
    for tag in soup.find_all(re.compile(r"^ix:", re.IGNORECASE)):
        tag.unwrap()

    # Convert <table> elements to tab-separated text so multi-column
    # numeric tables (revenue breakdowns, etc.) keep their values on the
    # same row instead of scattering across newlines.
    for table in soup.find_all("table"):
        rows_text = []
        for tr in table.find_all("tr"):
            cells = []
            for td in tr.find_all(["td", "th"]):
                cell_text = td.get_text(separator=" ", strip=True)
                # Collapse internal whitespace
                cell_text = re.sub(r"\s+", " ", cell_text).strip()
                if cell_text:
                    cells.append(cell_text)
            if cells:
                rows_text.append("\t".join(cells))
        table.replace_with(soup.new_string("\n".join(rows_text) + "\n"))

    full_text = soup.get_text(separator="\n")

    # Remove standalone page numbers and page-header labels
    full_text = re.sub(r"(?m)^\s*\d{1,3}\s*$", "", full_text)
    # Remove page-header lines like "PART I\nItem 2\n " that repeat on every page
    full_text = re.sub(r"(?m)^PART\s+I+\nItem\s+\d+[A-Ca-c]?\n", "", full_text)

    # Find PART I and PART II content boundaries.
    # Many filings have a TOC first, then the actual content. Use the LAST
    # occurrence of the section headers to skip the TOC.
    part1_matches = list(re.finditer(r"PART\s+I[\.\s\u2014\u2013—–:_-]+\s*FINANCIAL\s+INFORMATION", full_text, re.IGNORECASE))
    part2_matches = list(re.finditer(r"PART\s+II[\.\s\u2014\u2013—–:_-]+\s*OTHER\s+INFORMATION", full_text, re.IGNORECASE))

    part1_match = part1_matches[-1] if part1_matches else None
    part2_match = part2_matches[-1] if part2_matches else None

    # Fallback: simple patterns, last occurrence
    if not part1_match:
        fallback = list(re.finditer(r"PART\s+I(?!\s*I)", full_text, re.IGNORECASE))
        part1_match = fallback[-1] if fallback else None
    if not part2_match:
        fallback = list(re.finditer(r"PART\s+II(?!\s*I)", full_text, re.IGNORECASE))
        part2_match = fallback[-1] if fallback else None

    if not part1_match:
        print("  WARNING: Could not find PART I marker")
    if not part2_match:
        print("  WARNING: Could not find PART II marker")

    part1_start = part1_match.start() if part1_match else 0
    part2_start = part2_match.start() if part2_match else len(full_text) // 2

    part1_text = full_text[part1_start:part2_start]
    part2_text = full_text[part2_start:]

    sections = {}

    # Parse Part I items (1-4)
    # Use case-sensitive 'ITEM' to match content headers, not TOC/page headers
    for item_key in ["part1_item1", "part1_item2", "part1_item3", "part1_item4"]:
        num = item_key.split("_")[1].replace("item", "")

        # Case-sensitive: match uppercase ITEM (content header)
        start_pat = re.compile(rf"ITEM\s*{num}(?!\d|[a-z])[\.\s\u2014\u2013—–:-]")
        next_num = str(int(num) + 1)
        if int(num) < 4:
            end_pat = re.compile(rf"ITEM\s*{next_num}(?!\d)[\.\s\u2014\u2013—–:-]")
        else:
            end_pat = re.compile(r"PART\s+II|ITEM\s+1", re.IGNORECASE)

        start_m = start_pat.search(part1_text)
        if not start_m:
            # Fallback: case-insensitive
            start_pat_ci = re.compile(rf"ITEM\s*{num}(?!\d|[a-z])[\.\s\u2014\u2013—–:-]", re.IGNORECASE)
            start_m = start_pat_ci.search(part1_text)

        if not start_m:
            print(f"  WARNING: Could not find {item_key}")
            sections[item_key] = ""
            continue

        end_m = end_pat.search(part1_text, start_m.end())
        end_pos = end_m.start() if end_m else len(part1_text)

        sections[item_key] = clean_text(part1_text[start_m.start():end_pos])
        print(f"  Extracted {item_key}: {len(sections[item_key])} chars")

    # Parse Part II items (1, 1A, 2-6)
    # Case-sensitive patterns for content headers
    part2_items = [
        ("part2_item1", r"ITEM\s*1(?!\d|[a-z])[\.\s\u2014\u2013—–:-]", r"ITEM\s*1\s*A[\.\s\u2014\u2013—–:-]"),
        ("part2_item1a", r"ITEM\s*1\s*A[\.\s\u2014\u2013—–:-]", r"ITEM\s*2(?!\d)[\.\s\u2014\u2013—–:-]"),
        ("part2_item2", r"ITEM\s*2(?!\d)[\.\s\u2014\u2013—–:-]", r"ITEM\s*3(?!\d)[\.\s\u2014\u2013—–:-]"),
        ("part2_item3", r"ITEM\s*3(?!\d)[\.\s\u2014\u2013—–:-]", r"ITEM\s*4(?!\d)[\.\s\u2014\u2013—–:-]"),
        ("part2_item4", r"ITEM\s*4(?!\d)[\.\s\u2014\u2013—–:-]", r"ITEM\s*5(?!\d)[\.\s\u2014\u2013—–:-]"),
        ("part2_item5", r"ITEM\s*5(?!\d)[\.\s\u2014\u2013—–:-]", r"ITEM\s*6(?!\d)[\.\s\u2014\u2013—–:-]"),
        ("part2_item6", r"ITEM\s*6(?!\d)[\.\s\u2014\u2013—–:-]", r"SIGNATURES?\s"),
    ]

    for item_key, start_regex, end_regex in part2_items:
        # Case-sensitive first
        start_pat = re.compile(start_regex)
        end_pat = re.compile(end_regex)

        start_m = start_pat.search(part2_text)
        if not start_m:
            # Fallback: case-insensitive
            start_m = re.compile(start_regex, re.IGNORECASE).search(part2_text)

        if not start_m:
            print(f"  WARNING: Could not find {item_key}")
            sections[item_key] = ""
            continue

        end_m = end_pat.search(part2_text, start_m.end())
        if not end_m:
            end_m = re.compile(end_regex, re.IGNORECASE).search(part2_text, start_m.end())
        end_pos = end_m.start() if end_m else len(part2_text)

        sections[item_key] = clean_text(part2_text[start_m.start():end_pos])
        print(f"  Extracted {item_key}: {len(sections[item_key])} chars")

    # Fill missing
    for k in ALL_10Q_ITEMS:
        if k not in sections:
            sections[k] = ""

    return sections


def fetch_filing_dates(cik, accession):
    cik_padded = cik.zfill(10)
    url = f"https://data.sec.gov/submissions/CIK{cik_padded}.json"
    print(f"  Fetching filing metadata...")
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    time.sleep(0.2)

    data = resp.json()
    filings = data["filings"]["recent"]
    accession_clean = accession.replace("-", "")

    for i, acc in enumerate(filings["accessionNumber"]):
        if acc.replace("-", "") == accession_clean:
            return {
                "reportDate": filings["reportDate"][i],
                "filingDate": filings["filingDate"][i],
            }

    print("  WARNING: Could not find accession in SEC submissions API")
    return {"reportDate": "", "filingDate": ""}


def determine_fiscal_quarter(report_date):
    """Guess fiscal quarter from report date month."""
    month = int(report_date.split("-")[1]) if report_date else 0
    # Common fiscal year patterns
    # Calendar year-end (Dec): Q1=Mar, Q2=Jun, Q3=Sep, Q4=Dec
    # June year-end (MSFT): Q1=Sep, Q2=Dec, Q3=Mar, Q4=Jun
    # September year-end (Apple): Q1=Dec, Q2=Mar, Q3=Jun, Q4=Sep
    # We'll return the month and let the user override via --fiscal-quarter
    return month


def main():
    parser = argparse.ArgumentParser(description="Fetch and parse a 10-Q filing from SEC EDGAR")
    parser.add_argument("--cik", required=True)
    parser.add_argument("--accession", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--cusip6", required=True)
    parser.add_argument("--fiscal-year", required=True, type=int)
    parser.add_argument("--fiscal-quarter", required=True, help="e.g. Q1, Q2, Q3, Q4")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    root_dir = os.path.dirname(os.path.abspath(__file__))
    output_dir = os.path.join(root_dir, args.output_dir, "form10q")
    os.makedirs(output_dir, exist_ok=True)

    # Fetch filing dates
    print(f"Fetching {args.name}'s 10-Q filing metadata...")
    date_info = fetch_filing_dates(args.cik, args.accession)
    report_date = date_info["reportDate"]
    filing_date = date_info["filingDate"]
    print(f"  Report date: {report_date}, Filing date: {filing_date}")

    # Build filing URL
    accession_no_dashes = args.accession.replace("-", "")
    report_date_nodash = report_date.replace("-", "")
    filing_url = (
        f"https://www.sec.gov/Archives/edgar/data/{args.cik}/"
        f"{accession_no_dashes}/{args.ticker.lower()}-{report_date_nodash}.htm"
    )

    print(f"\nFetching 10-Q HTML...")
    html_content = fetch_url(filing_url)
    print(f"  Downloaded {len(html_content)} bytes")

    print("\nParsing sections...")
    sections = extract_10q_sections(html_content)

    # Build form ID
    form_id = f"{args.ticker.lower()}-10q-{report_date}"

    result = {k: sections.get(k, "") for k in ALL_10Q_ITEMS}
    result.update({
        "formType": "10-Q",
        "formId": form_id,
        "cik": args.cik,
        "cusip6": args.cusip6,
        "cusip": [f"{args.cusip6}100"],
        "names": [args.name],
        "source": filing_url,
        "periodOfReport": report_date,
        "fiscalQuarter": args.fiscal_quarter,
        "fiscalYear": args.fiscal_year,
        "filingDate": filing_date,
    })

    # Validate
    total_chars = sum(len(result[k]) for k in ALL_10Q_ITEMS)
    print(f"\nTotal extracted text: {total_chars} characters")
    for k in ALL_10Q_ITEMS:
        c = len(result[k])
        print(f"  {k}: {c} chars{' (EMPTY)' if c == 0 else ''}")

    output_file = os.path.join(output_dir, f"{form_id}.json")
    with open(output_file, "w") as f:
        json.dump(result, f, indent=2)
    print(f"\nSaved to {output_file}")


if __name__ == "__main__":
    main()

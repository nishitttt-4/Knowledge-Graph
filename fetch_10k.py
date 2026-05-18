"""
Generic 10-K fetcher for any SEC-filing company.

Usage:
    .venv/bin/python fetch_10k.py \
        --cik 789019 \
        --accession 0000950170-25-100235 \
        --ticker msft \
        --name "MICROSOFT CORP" \
        --cusip6 594918 \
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

ALL_ITEM_KEYS = [
    "item1", "item1a", "item1b", "item1c",
    "item2", "item3", "item4",
    "item5", "item6",
    "item7", "item7a",
    "item8",
    "item9", "item9a", "item9b", "item9c",
    "item10", "item11", "item12", "item13", "item14",
    "item15", "item16",
]

SECTION_PATTERNS = {
    "item1": (
        re.compile(r"item\s*1(?!\d|[a-c])[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*1\s*a[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item1a": (
        re.compile(r"item\s*1\s*a[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*1\s*b[\.\s\u2014\u2013\-]|item\s*2(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item1b": (
        re.compile(r"item\s*1\s*b[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*1\s*c[\.\s\u2014\u2013\-]|item\s*2(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item1c": (
        re.compile(r"item\s*1\s*c[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*2(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item2": (
        re.compile(r"item\s*2(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*3(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item3": (
        re.compile(r"item\s*3(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*4(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item4": (
        re.compile(r"item\s*4(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*5(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item5": (
        re.compile(r"item\s*5(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*6(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item6": (
        re.compile(r"item\s*6(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*7(?!\d|[a-a])[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item7": (
        re.compile(r"item\s*7(?!\d|[a-a])[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*7\s*a[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item7a": (
        re.compile(r"item\s*7\s*a[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*8(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item8": (
        re.compile(r"item\s*8(?!\d)[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*9(?!\d|[a-c])[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item9": (
        re.compile(r"item\s*9(?!\d|[a-c])[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*9\s*a[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item9a": (
        re.compile(r"item\s*9\s*a[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*9\s*b[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item9b": (
        re.compile(r"item\s*9\s*b[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*9\s*c[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item9c": (
        re.compile(r"item\s*9\s*c[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*10[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item10": (
        re.compile(r"item\s*10[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*11[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item11": (
        re.compile(r"item\s*11[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*12[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item12": (
        re.compile(r"item\s*12[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*13[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item13": (
        re.compile(r"item\s*13[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*14[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item14": (
        re.compile(r"item\s*14[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*15[\.\s\u2014\u2013\-]", re.IGNORECASE),
    ),
    "item15": (
        re.compile(r"item\s*15[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"item\s*16[\.\s\u2014\u2013\-]|signatures?\s", re.IGNORECASE),
    ),
    "item16": (
        re.compile(r"item\s*16[\.\s\u2014\u2013\-]", re.IGNORECASE),
        re.compile(r"signatures?\s", re.IGNORECASE),
    ),
}


def fetch_url(url):
    """Fetch URL with SEC-compliant rate limiting."""
    print(f"  Fetching {url[:80]}...")
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    time.sleep(0.2)
    return resp.text


def clean_text(text):
    """Clean extracted text."""
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)
    return text.strip()


def _strip_page_headers(text):
    """Remove repeated page headers like '29\\nPART I\\nItem 1A' from filing text."""
    # Remove standalone page header lines: "PART I", "PART II", etc.
    text = re.sub(r"(?m)^\s*PART\s+[IV]+\s*$", "", text)
    # Remove standalone item references in headers: "Item 1A", "Item 2, 3, 4"
    text = re.sub(
        r"(?m)^\s*Item\s+\d+[A-Ca-c]?(?:\s*,\s*\d+[A-Ca-c]?)*\s*$", "", text
    )
    # Remove standalone page numbers
    text = re.sub(r"(?m)^\s*\d{1,3}\s*$", "", text)
    return text


def extract_sections_from_html(html_content):
    """Extract all Items (1 through 16) from 10-K HTML.

    Two-pass approach:
    1. Find all definitive section headers (uppercase ITEM X. TITLE) and their positions
    2. Extract content between consecutive headers
    """
    soup = BeautifulSoup(html_content, "html.parser")

    # Unwrap inline XBRL tags so their numeric content survives get_text().
    for tag in soup.find_all(re.compile(r"^ix:", re.IGNORECASE)):
        tag.unwrap()

    # Convert <table> elements to tab-separated text so multi-column
    # numeric tables keep their values on the same row.
    for table in soup.find_all("table"):
        rows_text = []
        for tr in table.find_all("tr"):
            cells = []
            for td in tr.find_all(["td", "th"]):
                cell_text = td.get_text(separator=" ", strip=True)
                cell_text = re.sub(r"\s+", " ", cell_text).strip()
                if cell_text:
                    cells.append(cell_text)
            if cells:
                rows_text.append("\t".join(cells))
        table.replace_with(soup.new_string("\n".join(rows_text) + "\n"))

    full_text = soup.get_text(separator="\n")
    full_text = _strip_page_headers(full_text)

    # Pass 1: Build a combined pattern to find ALL item markers at once
    # This lets us measure the gap between consecutive markers
    all_item_markers = []
    for item_key, (start_pattern, _) in SECTION_PATTERNS.items():
        for m in start_pattern.finditer(full_text):
            all_item_markers.append((m.start(), item_key, m))
    all_item_markers.sort(key=lambda x: x[0])

    # Pass 2: For each item, pick the best occurrence.
    # Actual section headers use uppercase "ITEM" and appear at the start
    # of a line with substantial content after them.
    header_positions = {}
    for item_key in ALL_ITEM_KEYS:
        occurrences = [(pos, key, m) for pos, key, m in all_item_markers if key == item_key]
        if not occurrences:
            print(f"  WARNING: Could not find {item_key} start marker")
            continue

        best_pos = None
        best_score = -1
        for pos, _, m in occurrences:
            matched_text = m.group()
            score = 0

            # Strong bonus for uppercase "ITEM" (actual section header)
            if matched_text.startswith("ITEM"):
                score += 10000

            # Bonus for being at start of a line
            if pos == 0 or full_text[pos - 1] == "\n":
                score += 5000

            # Gap to next different-item marker (content size)
            gap = len(full_text) - pos
            for other_pos, other_key, _ in all_item_markers:
                if other_pos > pos + 50 and other_key != item_key:
                    gap = other_pos - pos
                    break
            score += gap

            if score > best_score:
                best_score = score
                best_pos = pos

        if best_pos is not None:
            header_positions[item_key] = best_pos

    # Pass 2: Extract content between headers, using header order
    # Sort headers by position to determine boundaries
    sorted_headers = sorted(header_positions.items(), key=lambda x: x[1])

    sections = {}
    for i, (item_key, start_pos) in enumerate(sorted_headers):
        # End at the next header's position, or EOF
        if i + 1 < len(sorted_headers):
            end_pos = sorted_headers[i + 1][1]
        else:
            end_pos = len(full_text)

        section_text = full_text[start_pos:end_pos]
        section_text = clean_text(section_text)
        sections[item_key] = section_text
        print(f"  Extracted {item_key}: {len(section_text)} characters")

    # Post-process: if any section contains a later section's header
    # at the start of a line, trim it there. This catches cases where
    # the gap-based selection chose an occurrence that absorbed later items.
    ordered_keys = [k for k in ALL_ITEM_KEYS if k in sections and sections[k]]
    for idx, item_key in enumerate(ordered_keys):
        text = sections[item_key]
        for later_key in ordered_keys[idx + 1 :]:
            start_pat = SECTION_PATTERNS[later_key][0]
            # Only match at start of line to avoid inline cross-references
            line_pat = re.compile(r"(?:^|\n)\s*" + start_pat.pattern, re.IGNORECASE)
            match = line_pat.search(text)
            if match and match.start() > 0:
                sections[item_key] = clean_text(text[: match.start()])
                print(f"  Trimmed {item_key}: {len(sections[item_key])} chars")
                break

    # Fill missing items with empty string
    for item_key in ALL_ITEM_KEYS:
        if item_key not in sections:
            sections[item_key] = ""

    return sections


def fetch_filing_dates(cik, accession):
    """Fetch fiscalYear, fiscalYearEnd, and filingDate from SEC submissions API."""
    cik_padded = cik.zfill(10)
    url = f"https://data.sec.gov/submissions/CIK{cik_padded}.json"
    print(f"  Fetching filing metadata from {url[:60]}...")
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    time.sleep(0.2)

    data = resp.json()
    filings = data["filings"]["recent"]
    accession_clean = accession.replace("-", "")

    for i, acc in enumerate(filings["accessionNumber"]):
        if acc.replace("-", "") == accession_clean:
            report_date = filings["reportDate"][i]
            filing_date = filings["filingDate"][i]
            fiscal_year = int(report_date[:4])
            print(f"  Found: fiscalYear={fiscal_year}, fiscalYearEnd={report_date}, filingDate={filing_date}")
            return {
                "fiscalYear": fiscal_year,
                "fiscalYearEnd": report_date,
                "filingDate": filing_date,
            }

    print("  WARNING: Could not find accession in SEC submissions API")
    year_part = int(accession.split("-")[1])
    fiscal_year = 2000 + year_part
    return {"fiscalYear": fiscal_year, "fiscalYearEnd": "", "filingDate": ""}


def main():
    parser = argparse.ArgumentParser(description="Fetch and parse a 10-K filing from SEC EDGAR")
    parser.add_argument("--cik", required=True, help="Company CIK number (e.g. 789019)")
    parser.add_argument("--accession", required=True, help="Filing accession number (e.g. 0000950170-25-100235)")
    parser.add_argument("--ticker", required=True, help="Company ticker (e.g. msft)")
    parser.add_argument("--name", required=True, help="Company name (e.g. 'MICROSOFT CORP')")
    parser.add_argument("--cusip6", required=True, help="6-digit CUSIP (e.g. 594918)")
    parser.add_argument("--output-dir", required=True, help="Output directory (e.g. data/microsoft)")
    args = parser.parse_args()

    root_dir = os.path.dirname(os.path.abspath(__file__))
    output_dir = os.path.join(root_dir, args.output_dir, "form10k")
    os.makedirs(output_dir, exist_ok=True)
    output_file = os.path.join(output_dir, f"{args.accession}.json")

    # Fetch filing dates first (we need report_date for the filing URL)
    print(f"Fetching {args.name}'s 10-K filing metadata...")
    date_info = fetch_filing_dates(args.cik, args.accession)

    # Build the filing URL
    accession_no_dashes = args.accession.replace("-", "")
    report_date = date_info["fiscalYearEnd"].replace("-", "")  # e.g. "20250630"
    filing_url = (
        f"https://www.sec.gov/Archives/edgar/data/{args.cik}/"
        f"{accession_no_dashes}/{args.ticker.lower()}-{report_date}.htm"
    )
    index_url = (
        f"https://www.sec.gov/Archives/edgar/data/{args.cik}/"
        f"{accession_no_dashes}/{args.accession}-index.htm"
    )

    print(f"\nFetching 10-K HTML...")
    html_content = fetch_url(filing_url)
    print(f"  Downloaded {len(html_content)} bytes")

    print("\nParsing sections...")
    sections = extract_sections_from_html(html_content)

    # Build JSON
    result = {key: sections.get(key, "") for key in ALL_ITEM_KEYS}
    result.update({
        "cik": args.cik,
        "cusip6": args.cusip6,
        "cusip": [f"{args.cusip6}100"],
        "names": [args.name],
        "source": index_url,
        "fiscalYear": date_info["fiscalYear"],
        "fiscalYearEnd": date_info["fiscalYearEnd"],
        "filingDate": date_info["filingDate"],
    })

    # Validate
    total_chars = sum(len(result[k]) for k in ALL_ITEM_KEYS)
    print(f"\nTotal extracted text: {total_chars} characters")
    for key in ALL_ITEM_KEYS:
        char_count = len(result[key])
        status = "" if char_count > 0 else " (EMPTY)"
        print(f"  {key}: {char_count} chars{status}")

    if total_chars < 1000:
        print("WARNING: Very little text extracted. The parsing may have failed.")

    # Save
    with open(output_file, "w") as f:
        json.dump(result, f, indent=2)
    print(f"\nSaved to {output_file}")

    # Create empty form13.csv if it doesn't exist
    form13_path = os.path.join(root_dir, args.output_dir, "form13.csv")
    if not os.path.exists(form13_path):
        with open(form13_path, "w") as f:
            f.write("companyName,cusip,cusip6,managerCik,managerName,managerAddress,reportCalendarOrQuarter,value,shares\n")
        print(f"Created empty {form13_path}")


if __name__ == "__main__":
    main()

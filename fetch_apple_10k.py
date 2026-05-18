"""
Fetch and parse Apple Inc's latest 10-K filing from SEC EDGAR.
Outputs a JSON file in the format expected by build_kg.py.
"""

import json
import os
import re
import time
import requests
from bs4 import BeautifulSoup

ACCESSION = "0000320193-25-000079"
CIK = "320193"
FILING_URL = f"https://www.sec.gov/Archives/edgar/data/{CIK}/000032019325000079/aapl-20250927.htm"
INDEX_URL = f"https://www.sec.gov/Archives/edgar/data/{CIK}/000032019325000079/0000320193-25-000079-index.htm"

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "apple", "form10k")
OUTPUT_FILE = os.path.join(OUTPUT_DIR, f"{ACCESSION}.json")

HEADERS = {
    "User-Agent": "NishitResearch nishit@example.com",
    "Accept-Encoding": "gzip, deflate",
}

# All 10-K item keys in order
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

# Section markers to look for in the 10-K (start_pattern, end_pattern)
# Negative lookaheads prevent e.g. "item 1" matching "item 10" or "item 1a"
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
    time.sleep(0.2)  # SEC rate limit: 10 req/sec
    return resp.text


def clean_text(text):
    """Clean extracted text."""
    # Collapse multiple newlines
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Remove excessive whitespace
    text = re.sub(r"[ \t]+", " ", text)
    # Strip leading/trailing whitespace per line
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)
    return text.strip()


def _strip_page_headers(text):
    """Remove repeated page headers like '29\\nPART I\\nItem 1A' from filing text."""
    text = re.sub(r"(?m)^\s*PART\s+[IV]+\s*$", "", text)
    text = re.sub(
        r"(?m)^\s*Item\s+\d+[A-Ca-c]?(?:\s*,\s*\d+[A-Ca-c]?)*\s*$", "", text
    )
    text = re.sub(r"(?m)^\s*\d{1,3}\s*$", "", text)
    return text


def extract_sections_from_html(html_content):
    """Extract all Items (1 through 16) from 10-K HTML."""
    soup = BeautifulSoup(html_content, "html.parser")

    # Get full text
    full_text = soup.get_text(separator="\n")
    full_text = _strip_page_headers(full_text)

    # Pass 1: Find ALL item markers in the text
    all_item_markers = []
    for item_key, (start_pattern, _) in SECTION_PATTERNS.items():
        for m in start_pattern.finditer(full_text):
            all_item_markers.append((m.start(), item_key, m))
    all_item_markers.sort(key=lambda x: x[0])

    # Pass 2: For each item, pick the best occurrence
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

            if matched_text.startswith("ITEM"):
                score += 10000
            if pos == 0 or full_text[pos - 1] == "\n":
                score += 5000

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

    # Pass 3: Extract content between headers
    sorted_headers = sorted(header_positions.items(), key=lambda x: x[1])

    sections = {}
    for i, (item_key, start_pos) in enumerate(sorted_headers):
        if i + 1 < len(sorted_headers):
            end_pos = sorted_headers[i + 1][1]
        else:
            end_pos = len(full_text)

        section_text = full_text[start_pos:end_pos]
        section_text = clean_text(section_text)
        sections[item_key] = section_text
        print(f"  Extracted {item_key}: {len(section_text)} characters")

    # Post-process: trim sections that contain later section headers
    ordered_keys = [k for k in ALL_ITEM_KEYS if k in sections and sections[k]]
    for idx, item_key in enumerate(ordered_keys):
        text = sections[item_key]
        for later_key in ordered_keys[idx + 1 :]:
            start_pat = SECTION_PATTERNS[later_key][0]
            line_pat = re.compile(r"(?:^|\n)\s*" + start_pat.pattern, re.IGNORECASE)
            match = line_pat.search(text)
            if match and match.start() > 0:
                sections[item_key] = clean_text(text[: match.start()])
                print(f"  Trimmed {item_key}: {len(sections[item_key])} chars")
                break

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
            report_date = filings["reportDate"][i]  # e.g. "2025-09-27"
            filing_date = filings["filingDate"][i]   # e.g. "2025-01-31"
            fiscal_year = int(report_date[:4])
            print(f"  Found: fiscalYear={fiscal_year}, fiscalYearEnd={report_date}, filingDate={filing_date}")
            return {
                "fiscalYear": fiscal_year,
                "fiscalYearEnd": report_date,
                "filingDate": filing_date,
            }

    print("  WARNING: Could not find accession in SEC submissions API")
    # Fallback: extract year from accession number (0000320193-25-000079 → 2025)
    year_part = int(accession.split("-")[1])
    fiscal_year = 2000 + year_part
    return {"fiscalYear": fiscal_year, "fiscalYearEnd": "", "filingDate": ""}


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    print("Fetching Apple's 10-K filing...")
    html_content = fetch_url(FILING_URL)
    print(f"  Downloaded {len(html_content)} bytes")

    print("\nFetching filing date metadata...")
    date_info = fetch_filing_dates(CIK, ACCESSION)

    print("\nParsing sections...")
    sections = extract_sections_from_html(html_content)

    # Build the output JSON
    result = {key: sections.get(key, "") for key in ALL_ITEM_KEYS}
    result.update({
        "cik": CIK,
        "cusip6": "037833",
        "cusip": ["037833100"],
        "names": ["APPLE INC"],
        "source": INDEX_URL,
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
    with open(OUTPUT_FILE, "w") as f:
        json.dump(result, f, indent=2)
    print(f"\nSaved to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()

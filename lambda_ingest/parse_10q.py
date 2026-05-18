"""
10-Q HTML parser — extracts Part I (items 1-4) and Part II (items 1-6)
from SEC 10-Q filing HTML.

Ported from fetch_10q.py for use in Lambda (no HTTP fetching, just parsing).
"""

import re

from bs4 import BeautifulSoup

ALL_10Q_ITEMS = [
    "part1_item1", "part1_item2", "part1_item3", "part1_item4",
    "part2_item1", "part2_item1a", "part2_item2", "part2_item3",
    "part2_item4", "part2_item5", "part2_item6",
]


def clean_text(text):
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def extract_10q_sections(html_content):
    """Parse 10-Q HTML into PART I / PART II sections."""
    soup = BeautifulSoup(html_content, "html.parser")

    # Unwrap inline XBRL tags
    for tag in soup.find_all(re.compile(r"^ix:", re.IGNORECASE)):
        tag.unwrap()

    # Convert tables to tab-separated text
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

    # Remove standalone page numbers and page-header labels
    full_text = re.sub(r"(?m)^\s*\d{1,3}\s*$", "", full_text)
    full_text = re.sub(r"(?m)^PART\s+I+\nItem\s+\d+[A-Ca-c]?\n", "", full_text)

    # Find PART I and PART II boundaries (last occurrence to skip TOC)
    part1_matches = list(re.finditer(
        r"PART\s+I[\.\s\u2014\u2013\u2014\u2013\u2014—–:_-]+\s*FINANCIAL\s+INFORMATION",
        full_text, re.IGNORECASE
    ))
    part2_matches = list(re.finditer(
        r"PART\s+II[\.\s\u2014\u2013\u2014\u2013\u2014—–:_-]+\s*OTHER\s+INFORMATION",
        full_text, re.IGNORECASE
    ))

    part1_match = part1_matches[-1] if part1_matches else None
    part2_match = part2_matches[-1] if part2_matches else None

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
    for item_key in ["part1_item1", "part1_item2", "part1_item3", "part1_item4"]:
        num = item_key.split("_")[1].replace("item", "")
        start_pat = re.compile(rf"ITEM\s*{num}(?!\d|[a-z])[\.\s\u2014\u2013—–:-]")
        next_num = str(int(num) + 1)
        if int(num) < 4:
            end_pat = re.compile(rf"ITEM\s*{next_num}(?!\d)[\.\s\u2014\u2013—–:-]")
        else:
            end_pat = re.compile(r"PART\s+II|ITEM\s+1", re.IGNORECASE)

        start_m = start_pat.search(part1_text)
        if not start_m:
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

    # Parse Part II items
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
        start_pat = re.compile(start_regex)
        end_pat = re.compile(end_regex)

        start_m = start_pat.search(part2_text)
        if not start_m:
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

    for k in ALL_10Q_ITEMS:
        if k not in sections:
            sections[k] = ""

    return sections

"""
10-K HTML parser — extracts all 16 items from SEC 10-K filing HTML.

Ported from fetch_10k.py for use in Lambda (no HTTP fetching, just parsing).
"""

import re

from bs4 import BeautifulSoup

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


def clean_text(text):
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _strip_page_headers(text):
    text = re.sub(r"(?m)^\s*PART\s+[IV]+\s*$", "", text)
    text = re.sub(
        r"(?m)^\s*Item\s+\d+[A-Ca-c]?(?:\s*,\s*\d+[A-Ca-c]?)*\s*$", "", text
    )
    text = re.sub(r"(?m)^\s*\d{1,3}\s*$", "", text)
    return text


def _html_to_text(html_content):
    """Parse HTML, unwrap XBRL, convert tables, return plain text."""
    soup = BeautifulSoup(html_content, "html.parser")

    for tag in soup.find_all(re.compile(r"^ix:", re.IGNORECASE)):
        tag.unwrap()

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
    return _strip_page_headers(full_text)


def extract_sections_from_html(html_content):
    """Extract all Items (1-16) from 10-K HTML."""
    full_text = _html_to_text(html_content)

    # Find ALL item markers
    all_item_markers = []
    for item_key, (start_pattern, _) in SECTION_PATTERNS.items():
        for m in start_pattern.finditer(full_text):
            all_item_markers.append((m.start(), item_key, m))
    all_item_markers.sort(key=lambda x: x[0])

    # Pick the best occurrence for each item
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

    sorted_headers = sorted(header_positions.items(), key=lambda x: x[1])

    sections = {}
    for i, (item_key, start_pos) in enumerate(sorted_headers):
        end_pos = sorted_headers[i + 1][1] if i + 1 < len(sorted_headers) else len(full_text)
        section_text = full_text[start_pos:end_pos]
        section_text = clean_text(section_text)
        sections[item_key] = section_text
        print(f"  Extracted {item_key}: {len(section_text)} characters")

    # Post-process: trim overlapping sections
    ordered_keys = [k for k in ALL_ITEM_KEYS if k in sections and sections[k]]
    for idx, item_key in enumerate(ordered_keys):
        text = sections[item_key]
        for later_key in ordered_keys[idx + 1:]:
            start_pat = SECTION_PATTERNS[later_key][0]
            line_pat = re.compile(r"(?:^|\n)\s*" + start_pat.pattern, re.IGNORECASE)
            match = line_pat.search(text)
            if match and match.start() > 0:
                sections[item_key] = clean_text(text[:match.start()])
                print(f"  Trimmed {item_key}: {len(sections[item_key])} chars")
                break

    for item_key in ALL_ITEM_KEYS:
        if item_key not in sections:
            sections[item_key] = ""

    return sections

"""
Parse earnings-call transcript JSON into prepared_remarks + Q&A text.

Input JSON format (from S3):
    {
        "event": {"year": 2026, "quarter": 4, "conference_date": "...", ...},
        "speakers": [
            {"speaker": "spk04", "text": "Greetings and welcome..."},
            {"speaker": "spk02", "text": "Good morning..."},
            ...
        ],
        "speaker_name_map_v2": {
            "spk04": {"name": "Melissa", "title": "Operator"},
            "spk02": {"name": "Sandra Coombs", "title": "Senior Vice President, Investor Relations..."},
            "spk08": {"name": "Richard Pops", "title": "Chief Executive Officer"},
            ...
        }
    }

Output:
    {"prepared_remarks": str, "qa": str}
"""

import re

# Titles that indicate company executives (not analysts, not operator)
_EXEC_TITLE_PATTERNS = [
    r"chief executive officer",
    r"chief financial officer",
    r"chief operating officer",
    r"chief commercial officer",
    r"chief medical officer",
    r"chief technology officer",
    r"chief scientific officer",
    r"\bceo\b",
    r"\bcfo\b",
    r"\bcoo\b",
    r"\bcmo\b",
    r"\bcto\b",
    r"\bcso\b",
    r"\bpresident\b",
    r"\bexecutive vice president\b",
    r"\bevp\b",
    r"\bsvp\b",
    r"senior vice president",
]

_IR_TITLE_PATTERNS = [
    r"investor relations",
    r"\bir\b",
]

_OPERATOR_TITLE_PATTERNS = [
    r"^operator$",
]

_ANALYST_TITLE_PATTERNS = [
    r"\banalyst\b",
]


def _classify_speaker(title):
    """Classify a speaker by their title. Returns one of: operator, ir, exec, analyst, unknown."""
    t = title.lower().strip()
    for pat in _OPERATOR_TITLE_PATTERNS:
        if re.search(pat, t):
            return "operator"
    for pat in _IR_TITLE_PATTERNS:
        if re.search(pat, t):
            return "ir"
    for pat in _EXEC_TITLE_PATTERNS:
        if re.search(pat, t):
            return "exec"
    for pat in _ANALYST_TITLE_PATTERNS:
        if re.search(pat, t):
            return "analyst"
    return "unknown"


def _short_role(title):
    """Extract a short role label from a title, e.g. 'Chief Executive Officer' -> 'CEO'."""
    t = title.lower().strip()
    role_map = [
        (r"chief executive officer|\bceo\b", "CEO"),
        (r"chief financial officer|\bcfo\b", "CFO"),
        (r"chief operating officer|\bcoo\b", "COO"),
        (r"chief commercial officer|\bcco\b", "CCO"),
        (r"chief medical officer|\bcmo\b", "CMO"),
        (r"chief technology officer|\bcto\b", "CTO"),
        (r"chief scientific officer|\bcso\b", "CSO"),
        (r"executive vice president|\bevp\b", "EVP"),
        (r"senior vice president.*investor relations", "SVP IR"),
        (r"senior vice president|\bsvp\b", "SVP"),
        (r"\bpresident\b", "President"),
    ]
    for pat, role in role_map:
        if re.search(pat, t):
            return role
    return title.split(",")[0].strip()


def parse_transcript_json(data):
    """
    Parse the transcript JSON into prepared_remarks + qa text.

    Args:
        data: parsed JSON dict with 'speakers' and 'speaker_name_map_v2' keys

    Returns:
        {"prepared_remarks": str, "qa": str, "turn_count": int,
         "prepared_turn_count": int, "qa_turn_count": int}
    """
    speakers_list = data.get("speakers", [])
    name_map = data.get("speaker_name_map_v2", {})

    # Build resolved turns: [(name, title, role_type, text), ...]
    turns = []
    for entry in speakers_list:
        spk_id = entry["speaker"]
        text = entry["text"].strip()
        if not text:
            continue
        info = name_map.get(spk_id, {"name": spk_id, "title": "Unknown"})
        name = info.get("name", spk_id)
        title = info.get("title", "Unknown")
        role_type = _classify_speaker(title)
        turns.append((name, title, role_type, text))

    # Deduplicate speaker IDs that map to the same person
    # (e.g. spk08 and spk09 both -> "Richard Pops, CEO")
    # Already handled since we resolve by name_map

    # Build exec name -> short role mapping
    exec_roles = {}
    ir_names = set()
    for spk_id, info in name_map.items():
        name = info.get("name", "")
        title = info.get("title", "")
        rt = _classify_speaker(title)
        if rt == "exec":
            exec_roles[name] = _short_role(title)
        elif rt == "ir":
            ir_names.add(name)

    # Split into prepared remarks vs Q&A
    # Q&A starts at the first operator turn that mentions "question"
    qa_start = None
    for i, (name, title, role_type, text) in enumerate(turns):
        if role_type == "operator" and i > 0:
            t_lower = text.lower()
            if "question" in t_lower and ("press" in t_lower or "star" in t_lower or "queue" in t_lower):
                qa_start = i
                break

    # Fallback: look for IR speaker handing off to Q&A
    if qa_start is None:
        for i, (name, title, role_type, text) in enumerate(turns):
            if role_type == "ir" and i > 2:
                t_lower = text.lower()
                if "q&a" in t_lower or "question" in t_lower:
                    qa_start = i + 1
                    break

    # Last fallback: first operator turn after index 3
    if qa_start is None:
        for i, (name, title, role_type, text) in enumerate(turns):
            if role_type == "operator" and i > 3:
                qa_start = i
                break

    if qa_start is None:
        qa_start = len(turns)

    prepared_turns = turns[:qa_start]
    qa_turns = turns[qa_start:]

    # Build prepared remarks text
    prepared_blocks = []
    speaker_counts = {}
    for name, title, role_type, text in prepared_turns:
        if role_type == "operator" and len(text) < 50:
            continue
        speaker_counts[name] = speaker_counts.get(name, 0) + 1
        n = speaker_counts[name]
        if name in exec_roles:
            role = exec_roles[name]
        elif name in ir_names:
            role = "IR"
        elif role_type == "operator":
            role = "Operator"
        else:
            role = "Speaker"
        suffix = f" {n}" if n > 1 else ""
        heading = f"{role} Remarks{suffix} - {name}"
        prepared_blocks.append(f"{heading}\n\n{text}")

    prepared_text = "\n\n".join(prepared_blocks)

    # Build Q&A text
    qa_blocks = []
    current_group = []
    current_analyst = None
    block_idx = 0

    known_non_analysts = set(exec_roles.keys()) | ir_names

    def flush():
        nonlocal current_group, current_analyst, block_idx
        if not current_group:
            return
        block_idx += 1
        analyst = current_analyst or "Unknown Analyst"
        heading = f"QA{block_idx} - {analyst}"
        lines = []
        for n, t, rt, txt in current_group:
            if rt != "operator" or len(txt) > 50:
                lines.append(f"{n}: {txt}")
        if lines:
            qa_blocks.append(f"{heading}\n\n" + "\n\n".join(lines))
        current_group = []
        current_analyst = None

    for name, title, role_type, text in qa_turns:
        if role_type == "operator":
            flush()
            current_group.append((name, title, role_type, text))
            continue
        if name not in known_non_analysts and name != "Unknown" and current_analyst is None:
            current_analyst = name
        current_group.append((name, title, role_type, text))

    flush()

    qa_text = "\n\n".join(qa_blocks)

    return {
        "prepared_remarks": prepared_text,
        "qa": qa_text,
        "turn_count": len(turns),
        "prepared_turn_count": len(prepared_turns),
        "qa_turn_count": len(qa_turns),
    }

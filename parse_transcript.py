"""
Parse the Apple earnings-call transcript (.docx) into a JSON whose shape matches
build_kg.step_1_mvg / step_2_expand_context expectations.

Output:
    data/single/apple/transcript/apple-transcript-q1-2026.json

Schema:
  prepared_remarks : str   (section text; sub-headings mark each speaker turn)
  qa              : str   (section text; sub-headings mark each analyst Q&A group)
  formId, formType="Transcript", cik, cusip6, names, source,
  fiscalYear, fiscalQuarter, periodOfReport
"""

import json
import os
import re
from docx import Document

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(ROOT_DIR, "data/single/apple/transcript")

TRANSCRIPTS = [
    {
        "docx": "AAPL Q1 2026 Transcript.docx",
        "formId": "apple-transcript-q1-2026",
        "fiscalYear": 2026,
        "fiscalQuarter": "Q1",
        "periodOfReport": "2026-01-29",
        "filingDate": "2026-01-29",
    },
    {
        "docx": "AAPL Q4 2025 Transcript.docx",
        "formId": "apple-transcript-q4-2025",
        "fiscalYear": 2025,
        "fiscalQuarter": "Q4",
        "periodOfReport": "2025-10-30",
        "filingDate": "2025-10-30",
    },
]

IR_SPEAKER = "Suhasini Chandramouli"
OPERATOR = "Operator"
EXECS = {"Timothy Cook": "CEO", "Kevan Parekh": "CFO"}

SPEAKER_RE = re.compile(r"^[A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+){1,3}$")


def is_speaker_line(text):
    t = text.strip()
    if not t:
        return False
    if t == OPERATOR:
        return True
    if len(t.split()) > 4:
        return False
    if t.endswith((".", ",", ";", ":", "!", "?")):
        return False
    return bool(SPEAKER_RE.match(t))


def parse_turns(docx_path):
    """Walk paragraphs, emit [(speaker, body_paragraphs), ...]."""
    doc = Document(docx_path)
    turns = []
    current_speaker = None
    current_body = []

    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        if is_speaker_line(text):
            if current_speaker is not None:
                turns.append((current_speaker, current_body))
            current_speaker = text
            current_body = []
        else:
            if current_speaker is None:
                continue
            current_body.append(text)

    if current_speaker is not None:
        turns.append((current_speaker, current_body))
    return turns


def split_prepared_vs_qa(turns):
    """Prepared remarks run until the first Operator turn; QA is the rest."""
    for i, (speaker, _) in enumerate(turns):
        if speaker == OPERATOR:
            return turns[:i], turns[i:]
    return turns, []


def build_prepared_remarks_text(prepared_turns):
    """One sub-heading per distinct speaker-role pair; body is their paragraphs.

    If a speaker appears more than once (e.g. Suhasini opens and later hands off),
    each occurrence gets its own numbered sub-heading so SubSection ids stay unique.
    """
    speaker_counts = {}
    blocks = []
    for speaker, body in prepared_turns:
        speaker_counts[speaker] = speaker_counts.get(speaker, 0) + 1
        n = speaker_counts[speaker]
        role = EXECS.get(speaker, "IR" if speaker == IR_SPEAKER else "Speaker")
        suffix = f" {n}" if n > 1 else ""
        heading = f"{role} Remarks{suffix} - {speaker}"
        body_text = "\n\n".join(body)
        blocks.append(f"{heading}\n\n{body_text}")
    return "\n\n".join(blocks)


def build_qa_text(qa_turns):
    """Group QA turns into analyst-led blocks. Each Operator turn opens a block.

    Sub-heading: 'QA{n} - {Analyst Name}'.
    Inside the block, each turn is rendered inline as '{Speaker}: {body}' so the
    chunker sees speaker attribution but does NOT treat it as a new sub-heading.
    """
    blocks = []
    current_group = []
    current_analyst = None
    block_idx = 0

    def flush():
        nonlocal current_group, current_analyst, block_idx
        if not current_group:
            return
        block_idx += 1
        analyst = current_analyst or "Unknown Analyst"
        heading = f"QA{block_idx} - {analyst}"
        lines = []
        for sp, body in current_group:
            joined = " ".join(body).strip()
            if joined:
                lines.append(f"{sp}: {joined}")
        blocks.append(f"{heading}\n\n" + "\n\n".join(lines))
        current_group = []
        current_analyst = None

    for speaker, body in qa_turns:
        if speaker == OPERATOR:
            flush()
            current_group.append((speaker, body))
            continue
        if speaker not in EXECS and speaker != IR_SPEAKER and speaker != OPERATOR:
            if current_analyst is None:
                current_analyst = speaker
        current_group.append((speaker, body))

    flush()
    return "\n\n".join(blocks)


def parse_one(spec):
    docx_path = os.path.join(ROOT_DIR, spec["docx"])
    print(f"\n=== {spec['docx']} -> {spec['formId']} ===")
    turns = parse_turns(docx_path)
    prepared_turns, qa_turns = split_prepared_vs_qa(turns)
    print(f"  {len(turns)} turns  (prepared={len(prepared_turns)}, qa={len(qa_turns)})")

    prepared_text = build_prepared_remarks_text(prepared_turns)
    qa_text = build_qa_text(qa_turns)

    payload = {
        "prepared_remarks": prepared_text,
        "qa": qa_text,
        "formType": "Transcript",
        "formId": spec["formId"],
        "cik": 320193,
        "cusip6": "037833",
        "cusip": ["037833100"],
        "names": ["APPLE INC"],
        "source": f"{spec['docx']} (local)",
        "fiscalYear": spec["fiscalYear"],
        "fiscalQuarter": spec["fiscalQuarter"],
        "periodOfReport": spec["periodOfReport"],
        "filingDate": spec["filingDate"],
    }

    out_path = os.path.join(OUT_DIR, f"{spec['formId']}.json")
    with open(out_path, "w") as fh:
        json.dump(payload, fh, indent=2)
    print(f"  wrote {out_path}  (prepared={len(prepared_text):,} chars, qa={len(qa_text):,} chars)")


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    for spec in TRANSCRIPTS:
        parse_one(spec)


if __name__ == "__main__":
    main()

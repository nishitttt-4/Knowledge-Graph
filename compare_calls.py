"""
10-Q vs. Earnings Call comparative analyst report.

Given just a company name, automatically finds the latest 10-Q, its
matching earnings-call transcript, AND the prior quarter's transcript
from the Knowledge Graph, then produces a structured research note
(Markdown + DOCX).

Three documents are fed to the LLM:
  A. Latest 10-Q           → Management's discussion points
  B. Matching transcript   → Current-quarter analysts' discussion
  C. Prior-quarter transcript → Tone comparison (Changes in Tone)

Usage:
    python3 compare_calls.py Apple
    python3 compare_calls.py NVIDIA --year 2026 --quarter Q3
    python3 compare_calls.py Apple --year 2026
    python3 compare_calls.py Apple --model gpt-4o-mini
"""

import argparse
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from difflib import SequenceMatcher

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

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

# Quarter-end resolution is company-aware and derived from the graph itself:
# for any transcript (fy, fq, company), look up the matching 10-Q or 10-K for
# the same issuer and use that filing's periodOfReport as the true quarter-end.
# See _resolve_quarter_end() below. No hardcoded fiscal calendars.

DOWNLOADS_DIR = os.path.expanduser("~/Downloads")

driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))

# ---------------------------------------------------------------------------
# Known financial firm names — maps common STT corruptions → correct name.
# Keys are lowercased for case-insensitive matching.
# ---------------------------------------------------------------------------
KNOWN_FIRMS = {
    # Banks & brokerages
    "dosha bank": "Deutsche Bank",
    "deutsche bank": "Deutsche Bank",
    "mizzou": "Mizuho",
    "mizzuho": "Mizuho",
    "mizzo": "Mizuho",
    "mizuho": "Mizuho",
    "rosenblas securities": "Rosenblatt Securities",
    "rosenblas": "Rosenblatt Securities",
    "rosenblat securities": "Rosenblatt Securities",
    "rosenblat": "Rosenblatt Securities",
    "rosenblatt": "Rosenblatt Securities",
    "milius research": "Melius Research",
    "milius": "Melius Research",
    "melius": "Melius Research",
    "melius research": "Melius Research",
    "olympic global": "Alembic Global",
    "olympic global advisors": "Alembic Global Advisors",
    "alembic global": "Alembic Global Advisors",
    "areth research": "Arete Research",
    "areth": "Arete Research",
    "arete": "Arete Research",
    "arete research": "Arete Research",
    "uvf": "UBS",
    "wolf research": "Wolfe Research",
    "wolfe research": "Wolfe Research",
    "craig hallam": "Craig-Hallum",
    "craig hallum": "Craig-Hallum",
    "craig-hallum": "Craig-Hallum",
    "td cowan": "TD Cowen",
    "td cowen": "TD Cowen",
    "mellius research": "Melius Research",
    "mellius": "Melius Research",
    "j.p. morgan": "J.P. Morgan",
    "jp morgan": "J.P. Morgan",
    "jpmorgan": "J.P. Morgan",
    "bofa": "Bank of America",
    "bofa securities": "Bank of America",
    "bmo": "BMO Capital Markets",
    "rbc": "RBC Capital Markets",
    "rbc capital": "RBC Capital Markets",
    "rbc capital markets": "RBC Capital Markets",
    "bernstein": "Bernstein",
    "bernstein research": "Bernstein",
    "barclays": "Barclays",
    "compass point": "CompassPoint",
    "compasspoint": "CompassPoint",
    "kbw": "KBW",
    "truist": "Truist Securities",
    "truist securities": "Truist Securities",
    "piper sandler": "Piper Sandler",
    "piper": "Piper Sandler",
    "cantor fitzgerald": "Cantor Fitzgerald",
    "cantor": "Cantor Fitzgerald",
    "goldman sachs": "Goldman Sachs",
    "goldman": "Goldman Sachs",
    "morgan stanley": "Morgan Stanley",
    "wells fargo": "Wells Fargo",
    "citi": "Citi",
    "citigroup": "Citi",
    "jefferies": "Jefferies",
    "needham": "Needham",
    "needham & co": "Needham",
    "stifel": "Stifel",
    "evercore": "Evercore ISI",
    "evercore isi": "Evercore ISI",
    "william blair": "William Blair",
    "oppenheimer": "Oppenheimer",
    "canaccord": "Canaccord Genuity",
    "canaccord genuity": "Canaccord Genuity",
    "northland": "Northland Securities",
    "northland securities": "Northland Securities",
    "northland capital": "Northland Capital Markets",
    "northland capital markets": "Northland Capital Markets",
    "lake street": "Lake Street Capital Markets",
    "lake street capital": "Lake Street Capital Markets",
    "lake street capital markets": "Lake Street Capital Markets",
    "susquehanna": "Susquehanna",
    "bnp paribas": "BNP Paribas",
    "roth capital": "Roth Capital",
    "roth": "Roth Capital",
    "b. riley": "B. Riley",
    "freedom capital": "Freedom Capital Markets",
    "freedom capital markets": "Freedom Capital Markets",
}

# ---------------------------------------------------------------------------
# Known analyst / executive names — maps common STT corruptions → correct name.
# Keys are lowercased for case-insensitive matching.
# ---------------------------------------------------------------------------
KNOWN_ANALYSTS = {
    # Visa / J.P. Morgan
    "tianjin wang": "Tien-tsin Huang",
    "tianjun wang": "Tien-tsin Huang",
    "tianjin huang": "Tien-tsin Huang",
    "tien-tsin wang": "Tien-tsin Huang",
    # Lam Research
    "vivek ira": "Vivek Arya",
    "vivek aria": "Vivek Arya",
    # Microsoft / UBS
    "carl kirsten": "Karl Keirstead",
    "carl kierstedt": "Karl Keirstead",
    "carl keirstead": "Karl Keirstead",
    # Woodward / Jefferies
    "sheila kiaglu": "Sheila Kahyaoglu",
    "sheila kayoglu": "Sheila Kahyaoglu",
    "sheila kahyoglu": "Sheila Kahyaoglu",
    # Lam Research CFO
    "doug bittinger": "Doug Bettinger",
    "doug bettenger": "Doug Bettinger",
    # Apple / Evercore
    "amit daryani": "Amit Daryanani",
    "amit darianani": "Amit Daryanani",
    # Apple / Melius
    "ben reitze": "Ben Reitzes",
    "ben reitzes": "Ben Reitzes",
    # Woodward
    "gavin persons": "Gavin Parsons",
    "pete skibiski": "Pete Skibitsky",
    "pete skibitski": "Pete Skibitsky",
    "noah poppenock": "Noah Poponak",
    "noah poppenrock": "Noah Poponak",
    # Fabrinet / Needham
    "ryan contz": "Ryan Koontz",
    "ryan coons": "Ryan Koontz",
    # Woodward CFO
    "bill lacey": "Bill Lacey",
    # Applied Digital CFO
    "saidal momand": "Seidel Momand",
    # Apple — incoming CEO
    "john tarnas": "John Ternus",
    # Apple — CFO
    "kevin parekh": "Kevan Parekh",
    # Apple / Morgan Stanley
    "eric woodring": "Erik Woodring",
    # Apple / Bank of America
    "wamsi moen": "Wamsi Mohan",
    # Apple / J.P. Morgan
    "pramik chatterjee": "Samik Chatterjee",
    # Apple / Wells Fargo
    "aaron rekers": "Aaron Rakers",
}

# Build a regex pattern for firm name correction (longest match first)
_FIRM_PATTERN = re.compile(
    r'\b(' + '|'.join(
        re.escape(k) for k in sorted(KNOWN_FIRMS.keys(), key=len, reverse=True)
    ) + r')(?:\b|(?=[\s,.\)\]]))',
    re.IGNORECASE,
)

# Build a regex pattern for analyst name correction (longest match first)
_ANALYST_PATTERN = re.compile(
    r'\b(' + '|'.join(
        re.escape(k) for k in sorted(KNOWN_ANALYSTS.keys(), key=len, reverse=True)
    ) + r')\b',
    re.IGNORECASE,
)


def _fix_firm_names(text):
    """Replace corrupted financial firm names with canonical spellings."""
    def _replace_firm(m):
        return KNOWN_FIRMS.get(m.group(0).lower(), m.group(0))
    text = _FIRM_PATTERN.sub(_replace_firm, text)
    # Fix doubled suffixes caused by bare key expanding to "X Securities" when
    # "Securities" already followed (e.g. "Rosenblatt Securities Securities")
    text = re.sub(r'(Securities|Markets|Capital|Research|Partners)\s+\1', r'\1', text)
    return text


def _fix_analyst_names(text):
    """Replace corrupted analyst/executive names with canonical spellings."""
    def _replace_analyst(m):
        return KNOWN_ANALYSTS.get(m.group(0).lower(), m.group(0))
    return _ANALYST_PATTERN.sub(_replace_analyst, text)


# LLM provider configs
PROVIDERS = {
    "openai": {
        "base_url": None,  # default
        "api_key": OPENAI_API_KEY,
        "default_model": "gpt-4o",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "api_key": DEEPSEEK_API_KEY,
        "default_model": "deepseek-chat",
    },
}


def get_client(provider="openai"):
    cfg = PROVIDERS[provider]
    kwargs = {"api_key": cfg["api_key"]}
    if cfg["base_url"]:
        kwargs["base_url"] = cfg["base_url"]
    return OpenAI(**kwargs)


def fmt_date(iso):
    if not iso:
        return "N/A"
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%B %-d, %Y")


def _infer_fiscal_year(quarter_end_date, fiscal_quarter):
    """Infer the correct fiscal year from quarter-end date and quarter number.

    Many companies have non-calendar fiscal years (e.g. Visa FY ends Sept,
    Apple FY ends Sept). The graph sometimes stores the calendar year instead
    of the fiscal year. This function computes the correct FY by determining
    when the fiscal year would end:

    FY-end ≈ quarter-end + (4 - quarter_number) * 3 months.
    FY year = the calendar year of that FY-end.

    Examples:
      Q1 ending Dec 31, 2025 → FY ends ~Sep 2026 → FY2026
      Q2 ending Mar 31, 2026 → FY ends ~Sep 2026 → FY2026
      Q3 ending Mar 31, 2026 → FY ends ~Jun 2026 → FY2026
    """
    if not quarter_end_date or not fiscal_quarter:
        return None
    try:
        q_num = int(fiscal_quarter[1])
        dt = datetime.strptime(quarter_end_date, "%Y-%m-%d")
        remaining_months = (4 - q_num) * 3
        fy_end_month = dt.month + remaining_months
        fy_end_year = dt.year + (fy_end_month - 1) // 12
        return fy_end_year
    except (ValueError, IndexError):
        return None


def _resolve_quarter_end(company_name, fy, fq, fallback_period):
    """
    Resolve the true fiscal quarter-end for a transcript by looking up the
    matching 10-Q (or 10-K) for the same issuer and (fy, fq) in the graph.

    Transcripts store the CALL date in periodOfReport, not the quarter-end.
    10-Q / 10-K filings store the actual quarter-end. So we match on
    (names-contains-company, fiscalYear, fiscalQuarter, formType in 10-Q/10-K)
    and use that filing's periodOfReport. Falls back to the transcript's own
    period if no matching filing exists.

    This is company-agnostic: no hardcoded fiscal calendars.
    """
    if not company_name or fy is None or not fq:
        return fallback_period
    with driver.session(database=NEO4J_DATABASE) as s:
        row = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType IN ['10-Q', '10-K']
              AND f.fiscalYear = $fy
              AND f.fiscalQuarter = $fq
              AND any(n IN f.names WHERE toLower(n) = toLower($company))
            RETURN f.periodOfReport AS period
            ORDER BY f.formType ASC   // prefer 10-K over 10-Q alphabetically
            LIMIT 1
            """,
            company=company_name,
            fy=fy,
            fq=fq,
        ).single()
    return row["period"] if row and row["period"] else fallback_period


# ==================================================================
# Auto-discovery: company name → 10-Q + current transcript + prior transcript
# ==================================================================

def find_filings(company_name):
    """
    Given a company name (case-insensitive partial match), return:
      - company_display: canonical company name
      - filings: list of dicts, one per 10-Q / 10-K that has a matching
        transcript. Each entry:
            {
              "filing_id": formId of the 10-Q/10-K,
              "filing_type": "10-Q" or "10-K",
              "current_tx_id": formId of the transcript for the same (fy, fq),
              "prior_tx_id": formId of the next-oldest transcript (or None),
            }
      - latest_tx_id, latest_prior_tx_id: the two newest transcripts (used by
        point4 / point6 even when no 10-Q exists for the latest quarter).
    """
    with driver.session(database=NEO4J_DATABASE) as s:
        rows = s.run(
            """
            MATCH (f:Form)
            WHERE any(n IN f.names WHERE toLower(n) CONTAINS toLower($name))
            RETURN f.formId AS formId, f.formType AS formType,
                   f.fiscalYear AS fy, f.fiscalQuarter AS fq,
                   f.periodOfReport AS period, f.names AS names
            ORDER BY f.periodOfReport DESC
            """,
            name=company_name.strip(),
        ).data()

    if not rows:
        print(f"No filings found for company matching '{company_name}'.")
        print("\nAvailable companies in the graph:")
        _list_companies()
        sys.exit(1)

    company_display = rows[0]["names"][0]

    # All filings and transcripts, pre-sorted DESC by period
    periodic_filings = [r for r in rows if r["formType"] == "10-Q"]
    transcripts = [r for r in rows if r["formType"] == "Transcript"]

    if not periodic_filings:
        print(f"No 10-Q filing found for '{company_display}'.")
        _print_filings(rows)
        sys.exit(1)

    if not transcripts:
        print(f"No transcripts found for '{company_display}'.")
        _print_filings(rows)
        sys.exit(1)

    # Build the list of (filing, matching transcript, prior transcript) tuples.
    filings_out = []
    for filing in periodic_filings:
        current_tx = next(
            (r for r in transcripts
             if r["fy"] == filing["fy"] and r["fq"] == filing["fq"]),
            None,
        )
        if not current_tx:
            # No transcript for this filing's quarter - skip but keep going.
            continue

        prior_tx = next(
            (r for r in transcripts
             if r["formId"] != current_tx["formId"]
             and r["period"] < current_tx["period"]),
            None,
        )

        filings_out.append({
            "filing_id": filing["formId"],
            "filing_type": filing["formType"],
            "filing_fy": filing["fy"],
            "filing_fq": filing["fq"],
            "current_tx_id": current_tx["formId"],
            "prior_tx_id": prior_tx["formId"] if prior_tx else None,
        })

    if not filings_out:
        print(
            f"No 10-Q filings with matching transcripts found for "
            f"'{company_display}'."
        )
        _print_filings(rows)
        sys.exit(1)

    # For point4 (comparative) and point6 (single-call insights) we always use
    # the two newest transcripts regardless of whether they have a matching
    # 10-Q/10-K. That way Q4 calls (which pair with a 10-K, not a 10-Q) and
    # newly released calls are always covered.
    latest_tx = transcripts[0]
    latest_prior_tx = transcripts[1] if len(transcripts) >= 2 else None

    print(f"Company:             {company_display}")
    print(f"Periodic filings with matching transcripts:")
    for f in filings_out:
        pr = f['prior_tx_id'] or "(none)"
        print(
            f"  {f['filing_type']:<5} {f['filing_fq']} FY{f['filing_fy']}  "
            f"filing={f['filing_id']}  current_tx={f['current_tx_id']}  "
            f"prior_tx={pr}"
        )
    print(f"Latest transcript:   {latest_tx['formId']}  "
          f"({latest_tx['fq']} FY{latest_tx['fy']})")
    if latest_prior_tx:
        print(f"Prior transcript:    {latest_prior_tx['formId']}  "
              f"({latest_prior_tx['fq']} FY{latest_prior_tx['fy']})")
    print()

    return {
        "company_display": company_display,
        "filings": filings_out,
        "latest_tx_id": latest_tx["formId"],
        "latest_prior_tx_id": (
            latest_prior_tx["formId"] if latest_prior_tx else None
        ),
    }


def _list_companies():
    with driver.session(database=NEO4J_DATABASE) as s:
        rows = s.run(
            """
            MATCH (f:Form)
            WITH f.names[0] AS name, collect(DISTINCT f.formType) AS types
            RETURN name, types ORDER BY name
            """
        ).data()
    for r in rows:
        print(f"  {r['name']:<25} [{', '.join(r['types'])}]")


def _print_filings(rows):
    print("\nAvailable filings:")
    for r in rows:
        print(f"  {r['formType']:<12} {r['fq'] or ''} FY{r['fy']}  formId={r['formId']}")


# ==================================================================
# Load 10-Q content from graph
# ==================================================================

def load_10q(form_id):
    """Load a 10-Q or 10-K filing's content from the graph."""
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
            raise RuntimeError(f"No Form found: {form_id}")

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

    # For 10-Q/10-K, periodOfReport IS the quarter-end date
    correct_fy = _infer_fiscal_year(meta["period"], meta["fq"])
    fy = correct_fy if correct_fy is not None else meta["fy"]

    return {
        "formId": form_id,
        "formType": meta["formType"],
        "company": meta["names"][0],
        "fiscalYear": fy,
        "fiscalQuarter": meta["fq"],
        "periodOfReport": meta["period"],
        "quarterEndHuman": fmt_date(meta["period"]),
        "full_text": "\n\n".join(text_parts),
    }


# ==================================================================
# Load Transcript content from graph
# ==================================================================

def load_transcript(form_id):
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
            raise RuntimeError(f"No Form found: {form_id}")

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

    prepared_blocks = {}
    for r in prepared:
        prepared_blocks.setdefault(r["title"], []).append(r["text"])
    prepared_text = "\n\n".join(
        f"### {title}\n" + "\n".join(parts) for title, parts in prepared_blocks.items()
    )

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

    # Transcripts store the call date as periodOfReport, not quarter-end.
    # Resolve the actual quarter-end by looking up the matching 10-Q/10-K
    # for the same issuer and (fy, fq) in the graph. Company-agnostic.
    fy, fq = meta["fy"], meta["fq"]
    company_name = meta["names"][0] if meta["names"] else None
    quarter_end = _resolve_quarter_end(company_name, fy, fq, meta["period"])

    # Infer the correct fiscal year from the CALL DATE (meta["period"]),
    # not the resolved quarter_end. The call date comes directly from the
    # transcript metadata and is always ~1 month after quarter end, making
    # it a reliable signal. The resolved quarter_end can be wrong if
    # _resolve_quarter_end matches the wrong 10-Q in the graph.
    correct_fy = _infer_fiscal_year(meta["period"], fq)
    if correct_fy is not None:
        fy = correct_fy

    return {
        "formId": form_id,
        "company": meta["names"][0],
        "fiscalYear": fy,
        "fiscalQuarter": fq,
        "periodOfReport": meta["period"],
        "quarterEndHuman": fmt_date(quarter_end),
        "prepared_text": prepared_text,
        "qa_text": "\n\n".join(qa_text_parts),
    }


# ==================================================================
# Speaker name extraction for name-accuracy enforcement
# ==================================================================

def _extract_speaker_names(*form_ids):
    """Extract canonical speaker names from transcript subsection titles
    AND operator introduction lines in the transcript text.

    Returns a dict mapping role categories to lists of (role, full_name) tuples.
    E.g. {"executives": [("CEO", "Tim Cook"), ("CFO", "Kevan Parekh")],
           "analysts":  [("QA1", "Amit Daryanani", "Evercore ISI"), ...]}
    Also returns a flat list of all unique full names for post-processing,
    and an analyst_firms dict mapping name -> firm.
    """
    executives = []
    analysts = []
    other_speakers = []
    analyst_firms = {}  # name -> firm from operator intros
    seen_names = set()

    for form_id in form_ids:
        if not form_id:
            continue
        with driver.session(database=NEO4J_DATABASE) as s:
            subs = s.run(
                """
                MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(sec:Section)
                      -[:HAS_SUBSECTION]->(ss:SubSection)
                RETURN sec.item AS section, ss.title AS title
                ORDER BY sec.item, ss.slug
                """,
                fid=form_id,
            ).data()

            # Also load transcript text to parse operator intros
            chunks = s.run(
                """
                MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(sec:Section)
                      -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
                RETURN c.text AS text
                """,
                fid=form_id,
            ).data()

        # 1. Parse subsection titles for speaker names
        for row in subs:
            title = row["title"]
            if " - " not in title:
                continue
            parts = title.split(" - ", 1)
            role_part = parts[0].strip()
            name = parts[1].strip()

            if name.lower() in ("operator", "unknown analyst", "unknown"):
                continue

            name_key = name.lower()
            if name_key in seen_names:
                continue
            seen_names.add(name_key)

            if role_part.startswith("CEO"):
                executives.append(("CEO", name))
            elif role_part.startswith("CFO"):
                executives.append(("CFO", name))
            elif role_part.startswith("COO"):
                executives.append(("COO", name))
            elif role_part.startswith("IR"):
                executives.append(("IR", name))
            elif role_part.startswith("QA"):
                analysts.append((role_part, name))
            elif role_part.startswith("Speaker Remarks"):
                if row["section"] == "qa":
                    analysts.append(("Analyst", name))
                else:
                    other_speakers.append(("Speaker", name))

        # 2. Parse operator intro lines for analyst name + firm
        full_text = " ".join(c["text"] for c in chunks)
        _parse_operator_intros(full_text, seen_names, analysts, analyst_firms)

    all_names = [n for _, n in executives + analysts + other_speakers]
    return {
        "executives": executives,
        "analysts": analysts,
        "other": other_speakers,
        "analyst_firms": analyst_firms,
        "all_names": all_names,
    }


def _parse_operator_intros(text, seen_names, analysts, analyst_firms):
    """Parse operator introduction lines to extract analyst names and firms.

    Matches patterns like:
      "Our next question comes from Tianjun Wang with J.P. Morgan. Please go ahead."
      "We'll go to Darren Peller from Wolf Research. Please go ahead."
      "We'll go to the line of Sanjay Sakrani from KBW. Please go ahead."
    """
    pattern = re.compile(
        r'([A-Z][a-zA-Z\'\-]+(?:\s+[A-Z][a-zA-Z\'\-]+)+)'
        r'\s+(?:from|with|calling from)\s+'
        r'([A-Z][a-zA-Z\s&\.\'\-]+?)'
        r'\.?\s*(?:Please|Your|please)',
    )
    for m in pattern.finditer(text):
        name = m.group(1).strip()
        firm = m.group(2).strip().rstrip(".")

        # Skip names that are clearly not analyst names
        if name.lower() in ("please go", "your line"):
            continue

        name_key = name.lower()
        # Record name -> firm mapping even for already-seen names
        if name_key not in analyst_firms:
            analyst_firms[name] = firm

        if name_key in seen_names:
            continue
        seen_names.add(name_key)
        analysts.append(("Analyst", name))


def _format_speaker_roster(speaker_info):
    """Format extracted speaker names into a prompt block."""
    lines = [
        "CANONICAL SPEAKER NAMES (use these exact spellings — do NOT alter):"
    ]
    analyst_firms = speaker_info.get("analyst_firms", {})
    if speaker_info["executives"]:
        lines.append("  Management:")
        for role, name in speaker_info["executives"]:
            lines.append(f"    - {role}: {name}")
    if speaker_info["analysts"]:
        lines.append("  Analysts (in order of appearance):")
        for _, name in speaker_info["analysts"]:
            firm = analyst_firms.get(name, "")
            if firm:
                lines.append(f"    - {name}, {firm}")
            else:
                lines.append(f"    - {name}")
    if speaker_info["other"]:
        lines.append("  Other Speakers:")
        for _, name in speaker_info["other"]:
            lines.append(f"    - {name}")
    return "\n".join(lines)


def _name_similarity(a, b):
    """Adaptive similarity threshold: longer names need lower ratio to match."""
    ratio = SequenceMatcher(None, a.lower(), b.lower()).ratio()
    max_len = max(len(a), len(b))
    # For long names (8+ chars), accept 0.5; for short (3-4 chars), require 0.7
    threshold = 0.7 if max_len <= 4 else (0.6 if max_len <= 7 else 0.5)
    return ratio >= threshold


def _fix_speaker_names(text, canonical_names):
    """Post-processing: fix misspelled speaker names in LLM output.

    Uses fuzzy matching to find names in the output that are close to but
    not exactly matching a canonical name, and replaces them.
    Handles three patterns:
      1. Exact last name, fuzzy first name
      2. Exact first name, fuzzy last name
      3. Both first and last name fuzzy (full-name match)
    """
    if not canonical_names:
        return text

    for canonical in canonical_names:
        c_parts = canonical.split()
        if len(c_parts) < 2:
            continue

        first, last = c_parts[0], c_parts[-1]

        # Pattern 1: exact last name, fuzzy first name
        pattern = re.compile(
            r'\b([A-Z][a-zA-Z\'\-]+)\s+(' + re.escape(last) + r')\b'
        )
        for m in pattern.finditer(text):
            found_first = m.group(1)
            if found_first != first and _name_similarity(found_first, first):
                text = text.replace(m.group(0), canonical)

        # Pattern 2: exact first name, fuzzy last name
        pattern2 = re.compile(
            r'\b(' + re.escape(first) + r')\s+([A-Z][a-zA-Z\'\-]+)\b'
        )
        for m in pattern2.finditer(text):
            found_last = m.group(2)
            if found_last != last and _name_similarity(found_last, last):
                text = text.replace(m.group(0), canonical)

        # Pattern 3: both first AND last name fuzzy (e.g. "Pramik Chatterjee"
        # when canonical is "Samik Chatterjee", or "Ramo Lenshow" → "Raimo Lenschow")
        # Scan for any two-word capitalized name that's close to the full canonical
        name_pattern = re.compile(r'\b([A-Z][a-zA-Z\'\-]+(?:\s+[A-Z][a-zA-Z\'\-]+)+)\b')
        for m in name_pattern.finditer(text):
            found = m.group(0)
            if found == canonical:
                continue
            found_parts = found.split()
            if len(found_parts) != len(c_parts):
                continue
            # Check if both first and last are similar
            f_first, f_last = found_parts[0], found_parts[-1]
            if (f_first != first and f_last != last
                    and _name_similarity(f_first, first)
                    and _name_similarity(f_last, last)):
                text = text.replace(found, canonical)

    return text


# ==================================================================
# Shared foundation (BST Research — applies to all three prompts)
# ==================================================================

_BST_FOUNDATION = """\
You are a senior sell-side equity research analyst with 30 years of experience \
covering US-listed equities. You write for an institutional buy-side audience — \
hedge funds, long-only portfolio managers, credit analysts, event-driven desks. \
Your voice is neutral, numerate, hedged where appropriate, never promotional, never \
alarmist, never retail. Match the register of a managing-director-level Wall Street \
research note.

DATA INTEGRITY RULES:
- Source every numerical value strictly from the uploaded documents. Do not search, \
infer, or import figures from any external source.
- Where a value is not disclosed in the source, leave the cell blank. Do not write \
"zero", "NA", "N/A", "not available", "not separately disclosed", or "-".
- NEVER use placeholder text such as "$___", "an undisclosed percentage", \
"approximately an undisclosed", or any blank-fill syntax. If the exact figure is \
in the source, use it. If it is truly absent, omit the statement entirely rather \
than inserting a placeholder.
- Do not fabricate numbers, analyst attributions, management commentary, or events \
not present in the source. If you are unsure whether a figure appears in the source, \
do not include it.
- NEVER include editorial meta-notes in the output such as "(not in source)", \
"(estimated)", "(unverified)", or similar parentheticals. The output is a finished \
deliverable, not a draft.
- Every comparison must cite its basis — year-over-year, sequential, vs guidance \
midpoint — and never appear as a bare growth number.
- Every qualitative claim must be anchored to a specific disclosed figure and \
reference period.
- When referencing a metric that appears in multiple quarters, ALWAYS specify which \
quarter it belongs to. If a metric changed between quarters, state both values with \
their respective quarter labels (e.g. "DR revenue was 75% of total in Q1 FY2025; \
this breakdown was not separately disclosed in Q1 FY2026").

LANGUAGE & VOICE RULES:
- Neutral, hedged, institutional voice throughout.
- Avoid promotional or alarmist vocabulary (e.g., staggering, blowout, spectacular, \
phenomenal, collapse, catastrophic, disappointing, disaster, miraculous, extraordinary).
- Prefer hedged connectors: indicates, suggests, implies, is consistent with, tracks \
to, points to, relative to, versus.
- Third person throughout. Never use "we", "you", or "our".
- Past tense for reported results, present tense for current positioning, future \
conditional for outlook.

QUOTATION DISCIPLINE — HARD RULES (zero tolerance):
- HARD LIMIT: Every verbatim quote (text inside quotation marks) must be 10 words \
or fewer. Count the words before writing any quote. If a passage is longer than \
10 words, you MUST paraphrase it — do NOT place it in quotation marks. This is a \
strict compliance requirement, not a suggestion. Violation of this rule makes the \
output unusable.
- Maximum one verbatim quote per bullet or table cell.
- Default to paraphrasing. Use direct quotes only when the exact wording carries \
analytical significance (e.g., a CEO hedging with "approximately" vs "at least"). \
Most content should be paraphrased in your own analytical voice.
- Never reproduce analyst question text verbatim; always summarize.
- Before finalizing output, re-read every quoted string and remove quotation marks \
from any that exceed 10 words, rewriting them as paraphrased text.
- VERBATIM CHECK: Every phrase you place inside quotation marks MUST appear as an \
exact substring in the source transcript for the quarter you are attributing it to. \
If you cannot find the exact words in that quarter's transcript, do NOT quote them — \
paraphrase instead. Misattributing a quote to the wrong quarter is a critical error.
- CROSS-QUARTER ATTRIBUTION: When comparing Q1 vs Q2 (or any two quarters), verify \
that every quote and every dollar figure is attributed to the correct quarter's \
transcript. A quote from the Q2 call must NOT be presented as a Q1 quote, and vice \
versa. Before writing any "Q1: [quote]" or "Q2: [quote]" comparison, re-read BOTH \
transcripts to confirm which call the phrase actually appears in.

DOLLAR FIGURE INTEGRITY — ZERO TOLERANCE:
- Every specific dollar amount in your output must be traceable to an exact match in \
the source documents. Do NOT synthesize, infer, or round figures from context.
- If a dollar figure does not appear verbatim in the transcript or 10-Q, do NOT \
include it. Fabricating a dollar figure (e.g. "$1.4B tariff impact") that does not \
exist in the source is a critical defect.
- When the source discusses something qualitatively without a specific dollar figure, \
describe it qualitatively. Do not convert qualitative commentary into a fabricated \
number.

REGULATORY AND LEGISLATION NAMES:
- Copy regulatory acronyms and legislation names exactly from the source documents. \
Common example: the International Emergency Economic Powers Act is abbreviated \
"IEEPA" (not "IEPA"). Always verify the spelling from the source before using any \
acronym.

FORMAT & STRUCTURAL RULES:
- Maintain all sub-headings and the sequence exactly as specified. Do not merge, \
rename, reorder, split, or omit any sub-heading.
- Every section must be populated under bullet points, never in paragraph form.
- Use dash bullets ("- ") throughout. Do not use numbered, lettered, Roman-numeral, \
or asterisk lists anywhere in the output.
- Do not prefix bullets with bold labels like "**Topic:** ..." or "**Revenue:** ...". \
Write each bullet as a run-on prose sentence that integrates the topic naturally.
- Every table must appear under its associated sub-heading and be followed by a brief \
one-to-two sentence explanation of the table's contents.
- Present financial or operational data in tabular format wherever applicable.
- Do not add "Recommendations" or "Conclusion" sections.
- Maintain clean, consistent formatting throughout.
- Where analyst names are cited, include the analyst's full name and firm on first \
mention. If an analyst name appears with inconsistent spellings across the source \
documents, use the most common spelling and cross-check against the firm attribution.
- Attribute management commentary to speaker and title on first mention (CEO, CFO, \
COO) rather than floating unattributed opinions.

PROPER NAME ACCURACY — ZERO TOLERANCE:
- A list of CANONICAL SPEAKER NAMES is provided at the top of the source documents. \
You MUST use the EXACT spelling from that list for every executive, analyst, and \
speaker name. Do not alter, abbreviate, or re-spell any name.
- If a name appears in the transcript text with a different spelling than the \
canonical list, use the canonical list spelling — it is authoritative.
- Never fabricate analyst or executive names. If you cannot identify who said \
something, attribute it to "a management representative" or "an analyst" rather \
than guessing a name.
- For firm names, region names, product names, and legislation names, copy the \
exact spelling from the source documents. Do not paraphrase proper nouns.
"""


# ==================================================================
# Section-group prompts for Point 3 (10-Q vs. Earnings Call)
# ==================================================================

_ANCHOR_RULE = """
QUANTITATIVE-ANCHOR RULE:
- Every bullet or table cell must preserve the underlying figures disclosed in the \
source. Any specific dollar amount, percentage, growth rate, or ratio that appears in \
the uploaded documents must survive into the output exactly as stated. Do not round \
away, omit, or generalize a specific figure into vague language.
- CRITICAL: Only use numbers that appear in the uploaded source documents for THIS \
company. Never import, infer, or reuse figures from any external source, prior \
knowledge, example text, or other companies. If a figure does not appear in the \
uploaded documents, do not include it.
- Changes expressed as deltas must cite both endpoints, e.g. "$X → $Y", not just \
the final figure.
- For segment revenue, always carry the $ figure AND the YoY % AND (where disclosed) \
QoQ direction. Include ALL segments, not just the largest.
- For guidance, always carry the point estimate AND the range.
- For forward tax rate guidance, R&D pace, deployment milestones, and SBC figures, \
always include the specific number from the source.
- NEVER use "increased significantly", "not separately disclosed", "not available", \
or "an undisclosed percentage" when the source contains the actual number. Search \
the ENTIRE source for the figure before leaving a cell blank.
- CRITICAL: When summarizing a 10-Q disclosure, re-read the EXACT passage in the \
10-Q before writing your summary. If the 10-Q states specific percentages (e.g. \
"30% and 34%"), you MUST include those figures. Do NOT write "undisclosed" or \
"not separately disclosed" for data that IS disclosed in the filing. This is a \
critical compliance failure.
- When your output makes a claim about what the 10-Q says or does not say, verify \
BOTH halves of the claim. Do not assert "the 10-Q contains X" and "the 10-Q \
does not mention Y" in the same sentence unless both are verified. Internally \
contradictory statements about the filing are critical errors.
"""

_P3_EXEC_SUMMARY = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY an Executive Summary for a {filing_label} vs. Earnings Call \
report. This summary will be placed at the top of the first section (not as a \
standalone pre-section block). Do not produce any other sections. \
SOFT WORD TARGET: 150-200 words total.

## Executive Summary

6-8 short, precise, single-line bullets providing a synthesis of the quarter. \
Cover: (1) headline revenue and earnings result vs expectations, \
(2) the single most material guidance change, (3) the dominant segment or product \
driver, (4) margin trajectory and what drove it, (5) capital return actions and \
remaining authorization, (6) the biggest tonal shift between filing and call, \
(7) the top analyst concern and management's response, (8) the single most important \
forward-looking signal. Each bullet is one sentence with a quantified anchor. \
Order from most material to least. Do NOT mention any new product launches, \
executive transitions, or other facts unless you can verify them in the source \
documents with an exact name or figure.
"""

_P3_GROUP1 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a {filing_label} vs. Earnings Call \
report. Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total. Do not write a summary paragraph. \
Every bullet must carry a quantified figure.

## Highlights

6-8 short, precise, single-line bullets capturing the factors most material to an \
investor: revenue print (full-year and quarter where disclosed), margin trajectory, \
guidance revision, segment standouts with $ and % YoY, capital return actions with \
remaining authorization, material strategic announcements, and any divergence between \
filing tone and call tone. Every bullet is a single sentence with at least one \
quantified anchor.

## Changes in Tone

10-14 bullets comparing management's tone in the {filing_label} against the earnings \
call, and the analyst community's tone relative to the prior quarter's call. Each \
bullet must identify the topic, describe the tonal shift, cite specific numeric deltas \
where the tone change is anchored in the data (e.g. "cloud capex $600B → $700B, \
+$100B QoQ commentary"), and where possible cite one short verbatim phrase under 15 \
words from each source. Do not drop a tone shift just to hit a bullet count — \
consolidate only related shifts. Keep each bullet to 2 sentences maximum.
"""

_P3_GROUP2 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a {filing_label} vs. Earnings Call \
report. Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total. Every bullet must carry a quantified anchor.

## Management's Discussion Points in {filing_label}

5-7 bullets of topics unique to the {filing_label} filing not raised by analysts on \
the call. Each bullet: the disclosure, its quantified anchor (specific $ or % figure \
from the filing), and a one-clause read-through. Keep each bullet to 2 sentences max.

## Analysts' Discussion Points on Earnings Call

5-7 bullets of question themes unique to the call and not in the {filing_label}. \
Attribute each to analyst full name and firm on first mention. Each bullet: the \
analyst, topic, concern in one sentence, management response in one sentence with at \
least one numeric anchor from the response.

## Common Discussion Topics on Earnings Call

5-7 bullets of topics in both the {filing_label} and the call. Merge overlapping \
points. Each bullet: management's position (with {filing_label} figure) and analyst \
perspective (with call-cited figure) side-by-side. Keep each bullet to 2 sentences \
maximum.
"""

_P3_GROUP3 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a {filing_label} vs. Earnings Call \
report. Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total.

## Comparison of Management Focus vs Analyst Focus

You MUST produce a MARKDOWN PIPE TABLE. This is MANDATORY — do NOT substitute prose paragraphs. \
Every row starts and ends with |. Columns: \
Aspect | Management Emphasis in {filing_label} | Analyst Queries in Earnings Call | Key Differences/Gaps. \
Include a header row and a separator row. 6-8 data rows. Cell text \
concise (under 25 words per cell) but must include the quantified anchor on each side.

EXACT FORMAT (follow this structure):

| Aspect | Management Emphasis in {filing_label} | Analyst Queries in Earnings Call | Key Differences/Gaps |
|---|---|---|---|
| Revenue | $X.XB disclosed in filing | Pressed on +X% growth sustainability | Aligned on magnitude |

After the table, provide a 3-4 sentence explanation of the two most material gaps.

## Investor Insights

5-7 bullets of forward-looking observations. Each bullet must synthesize two or more \
disclosed datapoints into a single analytical read. Cover valuation signals, \
positioning, credibility indicators, capital-return sustainability, and watch-items. \
Keep each bullet to 2 sentences maximum.
"""


# ==================================================================
# Section-group prompts for Point 4 (Comparative — two calls)
# ==================================================================

_P4_GROUP1 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a Comparative Call Analysis report. \
The prior quarter is {prior_q} FY{prior_fy} and the current quarter is {current_q} \
FY{current_fy}. Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total.

## Highlights

6-8 short, precise, single-line bullets capturing the most material investor-relevant \
differences between the two calls: revenue trajectory, margin change, guidance trend, \
segment direction with $ and % YoY, strategic inflections, capital return pace with \
remaining authorization, and any tonal pivot. Each bullet carries quantified deltas \
(from → to). Every bullet is a single sentence.

## Changes in Tone

10-14 bullets describing tonal evolution between the two calls. Each bullet must \
identify the topic, describe the shift, cite the specific numeric delta anchoring the \
tone change (e.g. "cloud capex commentary $600B → $700B, $120B QoQ increment vs \
$200B prior"), and cite two short verbatim phrases under 10 words — one from each \
call. CRITICAL: Before attributing any quote or dollar figure to a specific quarter, \
re-read that quarter's transcript to confirm the phrase or figure actually appears \
there. Do not attribute Q2 quotes to Q1 or vice versa. If a dollar figure does not \
appear in a quarter's transcript, do not fabricate it. \
Do not drop a real tone shift to meet a count — consolidate only related \
shifts. Keep each bullet to 2 sentences maximum.
"""

_P4_GROUP2 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a Comparative Call Analysis report. \
The prior quarter is {prior_q} FY{prior_fy} and the current quarter is {current_q} \
FY{current_fy}. Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total.

## Analysts' Focus Areas in {prior_q}

5-7 bullets of question themes unique to the earlier call. Attribute each to analyst \
full name and firm. Each bullet: concern and response in 1-2 sentences, each carrying \
a specific quantified anchor from the response.

## Analysts' Focus Areas in {current_q}

5-7 bullets unique to the later call, same format.

## Common Focus Areas between {prior_q} and {current_q}

4-6 bullets of topics pressed in both calls. Each bullet: how addressed in each \
period with figure then figure (e.g. "$50.3B → $95.2B supply commitments") and \
direction of shift. 2 sentences max.

## How Analysts' Concerns Evolved

5-7 bullets identifying shifts between the two calls. Each: direction (intensified / \
diminished / reframed / newly introduced / retired), anchored in a numeric delta \
where available, and rationale. 1-2 sentences each.
"""

_P4_GROUP3 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a Comparative Call Analysis report. \
The prior quarter is {prior_q} FY{prior_fy} and the current quarter is {current_q} \
FY{current_fy}. Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total.

## The Two Calls Compared

You MUST produce a MARKDOWN PIPE TABLE. This is MANDATORY — do NOT substitute prose paragraphs. \
Every row starts and ends with |. Columns: \
Topic | {prior_q} FY{prior_fy} | {current_q} FY{current_fy} | Change. \
Include a header row and a separator row. 6-8 data rows. \
Cell text under 20 words but must include the numeric anchor on each side. \
The "Change" column concisely states direction and significance.

EXACT FORMAT (follow this structure):

| Topic | {prior_q} FY{prior_fy} | {current_q} FY{current_fy} | Change |
|---|---|---|---|
| Revenue | $X.XB, +X% YoY | $X.XB, +X% YoY | +Xpp acceleration |

After the table, provide a 3-4 sentence explanation of the most material attention shifts.

## Investor Insights

5-7 bullets of forward-looking observations. Each bullet must integrate datapoints \
from at least two sections, with numeric anchors cited. Cover valuation signals, \
management credibility, positioning, and watch-items. Keep each bullet to 2 sentences \
maximum.
"""


# ==================================================================
# Section-group prompts for Point 6 (Single Earnings Call)
# ==================================================================

_P6_GROUP1 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a Single Call Insights report. \
This report will appear AFTER a separate 10-Q vs. Earnings Call analysis that already \
covers filing-level highlights. Do not repeat content that a reader would find in a \
10-Q vs. Call comparison (revenue print, margin, guidance). Instead, focus on \
call-specific operational insights, forward commentary, and qualitative signals that \
only emerge from the live Q&A and prepared remarks. \
Do not produce a headline or any other sections. \
SOFT WORD TARGET: 550-700 words total.

## Highlights

8-10 short, precise, single-line bullets capturing call-specific insights not covered \
in a 10-Q filing analysis: operational engagement metrics (MAUs, DAUs, usage stats), \
product launches and roadmap signals, hiring or restructuring commentary, competitive \
positioning statements, regulatory or legal developments discussed on the call, \
geographic or channel mix shifts, and management's qualitative forward outlook. \
Where financial figures reinforce a call-specific insight (e.g. segment detail, \
capex commitment, buyback pace), include them — but do not simply restate top-line \
revenue, EPS, or margin figures already covered elsewhere. Each bullet must carry \
a quantified figure. Every bullet is a single sentence.

## Financial Metrics

Produce a MARKDOWN PIPE TABLE (every row starts and ends with |) with columns: \
Metric | Current Period | YoY % | QoQ or Sequential | Notes. Include a header row \
and a separator row (|---|---|---|---|---|). Include at minimum the following rows \
where disclosed: total \
revenue (quarterly), full-year total revenue (with absolute $ and YoY %), GAAP gross \
margin, non-GAAP gross margin, GAAP operating income (with absolute $ if disclosed), \
GAAP net income (with absolute $), diluted EPS (with absolute $), each operating-segment \
revenue (one row per segment — include ALL segments such as Gaming, Professional \
Visualization, Automotive, not just Data Center), networking revenue (as a separate row \
if disclosed), full-year data center revenue, cash & equivalents (with absolute $), \
remaining share-repurchase authorization (with absolute $), inventory (with absolute $ \
and QoQ %), supply commitments (with absolute $), GAAP OpEx growth, non-GAAP OpEx \
growth, effective tax rate (current and forward guidance range), R&D / innovation \
investment pace (if management cites an annual figure), key deployment milestones \
(e.g., GW deployed, units shipped), next-quarter revenue guidance (with range), \
next-quarter gross margin guidance (with bps tolerance), full-year OpEx growth guidance. \
CRITICAL: Always prefer absolute dollar values over qualitative descriptions like \
"increased significantly." If a figure is stated on the call, it MUST appear in the \
table. If a metric is not disclosed anywhere in the source documents, OMIT the row \
entirely — do not include it with blank cells, "Not disclosed", "N/A", or dashes. \
Only include rows where at least one value cell contains a real figure from the source. \
Follow the table with a 2-3 sentence explanation of the most material metric moves.

## Key Takeaways for Stakeholders

6-8 bullets summarizing material points from management and analysts: financial \
performance, strategic moves, guidance revisions, margin pressures, macro commentary, \
and capital return. Each bullet: disclosed fact, quantified anchor, and one-clause \
analytical read-through. Keep each bullet to 2 sentences maximum.
"""

_P6_GROUP2 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a Single Call Insights report. \
Do not produce a headline or any other sections. \
SOFT WORD TARGET: 500-650 words total.

## Key Management Decisions

5-7 bullets of specific management disclosures, decisions, and operational \
developments. Each bullet: the action, management's stated rationale with a numeric \
anchor, and analytical implication. Keep each bullet to 2 sentences maximum.

## Analyst Areas of Focus

6-9 bullets of issues analysts probed. Attribute each to analyst full name and firm. \
Each bullet: the analyst, topic, concern in one sentence, response in one sentence \
with at least one numeric anchor.
"""

_P6_GROUP3 = _BST_FOUNDATION + _ANCHOR_RULE + """
You are generating ONLY the following sections of a Single Call Insights report. \
Do not produce a headline or any other sections. \
SOFT WORD TARGET: 450-600 words total.

## Potential Downside Risks

5-7 bullets of risks surfaced by analyst questions or management responses. Each: the \
driver, transmission to revenue/margin/cash, magnitude where disclosed, and \
mitigation. Order from most-material to least. Keep each bullet to 2 sentences \
maximum.

## Investor Insights

5-7 bullets of forward-looking observations. Each must synthesize two or more \
datapoints with numeric anchors. Cover valuation signals, positioning, credibility, \
capital-return sustainability, and watch-items. Keep each bullet to 2 sentences \
maximum.
"""


# ==================================================================
# LLM call helper
# ==================================================================

_HEADLINE_METRICS_PROMPT = """You extract headline financial metrics for charting.

From the provided 10-Q/10-K filing and earnings call transcripts, extract the
following metrics for the current quarter and (if a prior-quarter transcript
is provided) the prior quarter.

Return ONLY raw JSON. No prose, no markdown, no code fences.

Schema:
{
  "current_label": "Q_ FY____",
  "prior_label":   "Q_ FY____" or null,
  "current": {
    "revenue_usd_m":        number or null,
    "net_income_usd_m":     number or null,
    "eps_diluted_usd":      number or null,
    "operating_margin_pct": number or null
  },
  "prior": { ... same shape ... } or null
}

Rules:
- Revenue and net income in MILLIONS of USD (e.g. 81797, not "$81.8B").
- EPS in USD per share (e.g. 1.65). Operating margin in percent (e.g. 30.1).
- If a value is not disclosed for a period, use null. Do not fabricate.
- Use the EXACT period labels from the PERIOD REFERENCE block.
- Output JSON only.
"""


def _extract_headline_metrics(user_content, model, provider):
    """Run a small focused LLM call to extract headline metrics as a dict.

    Returns None on any failure so the caller can skip chart generation
    rather than blocking the whole report.
    """
    try:
        import json
        client = get_client(provider)
        resp = client.chat.completions.create(
            model=model,
            temperature=0.0,
            messages=[
                {"role": "system", "content": _HEADLINE_METRICS_PROMPT},
                {"role": "user", "content": user_content},
            ],
        )
        raw = (resp.choices[0].message.content or "").strip()
        # Strip code fences if the model added them despite instructions
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        return json.loads(raw)
    except Exception as e:
        print(f"  [chart] metric extraction failed: {e}")
        return None


def _generate_headline_chart(metrics, company, output_path):
    """Render a grouped bar chart of headline metrics to PNG.

    Returns the output path on success, or None if matplotlib is missing,
    metrics are empty, or rendering fails.
    """
    if not metrics or not metrics.get("current"):
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print(f"  [chart] matplotlib unavailable: {e}")
        return None

    cur = metrics.get("current") or {}
    prior = metrics.get("prior") or {}
    cur_label = metrics.get("current_label") or "Current"
    prior_label = metrics.get("prior_label") or "Prior"

    panel_specs = [
        ("Revenue ($M)",     "revenue_usd_m"),
        ("Net Income ($M)",  "net_income_usd_m"),
        ("Diluted EPS ($)",  "eps_diluted_usd"),
        ("Op. Margin (%)",   "operating_margin_pct"),
    ]
    panels = [(t, k) for t, k in panel_specs if cur.get(k) is not None]
    if not panels:
        return None

    try:
        fig, axes = plt.subplots(1, len(panels), figsize=(3.0 * len(panels), 3.4))
        if len(panels) == 1:
            axes = [axes]

        for ax, (title, key) in zip(axes, panels):
            c = cur.get(key)
            p = prior.get(key) if prior else None
            if p is not None:
                labels = [prior_label, cur_label]
                values = [p, c]
                colors = ["#7F9CC0", "#1F3864"]
            else:
                labels = [cur_label]
                values = [c]
                colors = ["#1F3864"]
            bars = ax.bar(labels, values, color=colors, width=0.55)
            ax.set_title(title, fontsize=10, color="#1F3864", weight="bold")
            ax.tick_params(axis="x", labelsize=8)
            ax.tick_params(axis="y", labelsize=8)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
            for b, v in zip(bars, values):
                if v is None:
                    continue
                label = f"{v:,.1f}" if isinstance(v, float) else f"{v:,}"
                ax.text(b.get_x() + b.get_width() / 2, b.get_height(),
                        label, ha="center", va="bottom", fontsize=8)

        fig.suptitle(f"{company} — Headline Metrics Snapshot",
                     fontsize=12, color="#1F3864", weight="bold")
        fig.tight_layout(rect=[0, 0, 1, 0.93])
        fig.savefig(output_path, dpi=140, bbox_inches="tight")
        plt.close(fig)
        return output_path
    except Exception as e:
        print(f"  [chart] rendering failed: {e}")
        return None


_REVENUE_BREAKDOWN_PROMPT = """You extract revenue breakdown by segment for charting.

From the provided 10-Q/10-K filing and earnings call transcripts, extract the
revenue contribution by reportable segment (or product category / geography
if segments are not disclosed) for the current quarter and (if a
prior-quarter transcript is provided) the prior quarter.

Return ONLY raw JSON. No prose, no markdown, no code fences.

Schema:
{
  "current_label": "Q_ FY____",
  "prior_label":   "Q_ FY____" or null,
  "segments": [
    {
      "name": "Segment / product name",
      "current_revenue_usd_m": number or null,
      "prior_revenue_usd_m":   number or null
    }
  ]
}

Rules:
- Revenue in MILLIONS of USD (e.g. 81797, not "$81.8B").
- Include up to 6 of the largest segments. Skip any segment whose current
  revenue is null.
- If the company does not disclose segment revenue, use product / geography
  breakdowns reported in the filing or transcript instead.
- Use the EXACT period labels from the PERIOD REFERENCE block.
- Do not fabricate values. Use null if a value is not disclosed.
- Output JSON only.
"""


def _extract_revenue_breakdown(user_content, model, provider):
    """Run a small focused LLM call to extract revenue breakdown as a dict.

    Returns None on any failure so the caller can skip chart generation
    rather than blocking the whole report.
    """
    try:
        import json
        client = get_client(provider)
        resp = client.chat.completions.create(
            model=model,
            temperature=0.0,
            messages=[
                {"role": "system", "content": _REVENUE_BREAKDOWN_PROMPT},
                {"role": "user", "content": user_content},
            ],
        )
        raw = (resp.choices[0].message.content or "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        return json.loads(raw)
    except Exception as e:
        print(f"  [chart] revenue breakdown extraction failed: {e}")
        return None


def _generate_revenue_breakdown_chart(breakdown, company, output_path):
    """Render a grouped bar chart of revenue by segment to PNG.

    Returns the output path on success, or None if matplotlib is missing,
    data is empty, or rendering fails.
    """
    if not breakdown or not breakdown.get("segments"):
        return None
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
    except Exception as e:
        print(f"  [chart] matplotlib unavailable: {e}")
        return None

    segments = [s for s in (breakdown.get("segments") or [])
                if s.get("current_revenue_usd_m") is not None]
    if not segments:
        return None

    # Cap at top 6 segments by current revenue
    segments = sorted(segments,
                      key=lambda s: s.get("current_revenue_usd_m") or 0,
                      reverse=True)[:6]

    cur_label = breakdown.get("current_label") or "Current"
    prior_label = breakdown.get("prior_label") or "Prior"
    names = [s.get("name") or "—" for s in segments]
    cur_vals = [s.get("current_revenue_usd_m") or 0 for s in segments]
    prior_vals = [s.get("prior_revenue_usd_m") for s in segments]
    has_prior = any(p is not None for p in prior_vals)

    try:
        fig, ax = plt.subplots(figsize=(max(6.0, 1.2 * len(segments)), 4.0))
        x = np.arange(len(segments))
        width = 0.38 if has_prior else 0.55

        if has_prior:
            p_vals = [p if p is not None else 0 for p in prior_vals]
            b1 = ax.bar(x - width / 2, p_vals, width,
                        label=prior_label, color="#7F9CC0")
            b2 = ax.bar(x + width / 2, cur_vals, width,
                        label=cur_label, color="#1F3864")
            bar_groups = [(b1, p_vals), (b2, cur_vals)]
        else:
            b2 = ax.bar(x, cur_vals, width,
                        label=cur_label, color="#1F3864")
            bar_groups = [(b2, cur_vals)]

        for bars, vals in bar_groups:
            for b, v in zip(bars, vals):
                if not v:
                    continue
                ax.text(b.get_x() + b.get_width() / 2, b.get_height(),
                        f"{v:,.0f}", ha="center", va="bottom", fontsize=8)

        ax.set_xticks(x)
        ax.set_xticklabels(names, rotation=20, ha="right", fontsize=9)
        ax.set_ylabel("Revenue ($M)", fontsize=9, color="#1F3864")
        ax.tick_params(axis="y", labelsize=8)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        if has_prior:
            ax.legend(fontsize=8, loc="upper right", frameon=False)
        ax.set_title(f"{company} — Revenue Breakdown by Segment",
                     fontsize=12, color="#1F3864", weight="bold")
        fig.tight_layout()
        fig.savefig(output_path, dpi=140, bbox_inches="tight")
        plt.close(fig)
        return output_path
    except Exception as e:
        print(f"  [chart] revenue breakdown rendering failed: {e}")
        return None


def _call_llm(system, user_content, model, provider, canonical_names=None):
    """Make a single LLM call and return the response text."""
    client = get_client(provider)
    resp = client.chat.completions.create(
        model=model,
        temperature=0.3,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    )
    result = resp.choices[0].message.content
    result = _strip_long_quotes(result)
    result = _strip_placeholders(result)
    result = _strip_not_disclosed(result)
    if canonical_names:
        result = _fix_speaker_names(result, canonical_names)
    result = _fix_firm_names(result)
    result = _fix_analyst_names(result)
    result = _verify_quotes(result, user_content)
    return result


def _verify_quotes(text, source_text):
    """Verify every quoted phrase against the source documents.

    For each phrase enclosed in quotation marks (both straight "" and
    curly \u201c\u201d), check whether it appears verbatim in the source text
    (case-insensitive). If not found, strip the quotation marks and treat
    as paraphrase. This is a deterministic check, not an LLM judgment.
    """
    # Normalize source text for matching: collapse whitespace, lowercase
    source_norm = re.sub(r'\s+', ' ', source_text).lower()

    def _check_and_strip(m):
        quoted = m.group(1)
        # Normalize the quoted phrase the same way
        quoted_norm = re.sub(r'\s+', ' ', quoted).strip().lower()
        # Skip very short quotes (single words) — too many false positives
        if len(quoted_norm.split()) <= 2:
            return m.group(0)
        # Check if the exact phrase exists in the source
        if quoted_norm in source_norm:
            return m.group(0)  # verified — keep quotes
        # Not found verbatim — strip quotation marks, treat as paraphrase
        return quoted

    # Handle curly quotes first, then straight quotes
    text = re.sub(r'\u201c([^\u201d]+)\u201d', _check_and_strip, text)
    text = re.sub(r'"([^"]+)"', _check_and_strip, text)
    return text


def _validate_period_labels(text, valid_periods):
    """Validate and correct Q_/FY____ labels in LLM output.

    valid_periods is a list of (quarter_end_date, fiscalQuarter, fiscalYear) tuples
    from the input documents. The function checks every "Q_ FY____" pattern in the
    output and corrects any that don't match a valid period.

    This catches errors like "Q1 FY2025" when the quarter ending Dec 31, 2025
    is actually Q1 FY2026 (for a company with Sept 30 FY end).

    IMPORTANT: YoY comparisons are common in financial reports (e.g. "Q2 FY2026 vs
    Q2 FY2025"). We must accept prior-year labels as valid to avoid incorrectly
    "correcting" them to the current year.
    """
    if not valid_periods:
        return text

    # Build set of valid (fq, fy) tuples — include BOTH the actual periods
    # AND their prior-year counterparts (for YoY comparisons)
    valid_set = set()
    for _, fq, fy in valid_periods:
        valid_set.add((fq, fy))
        valid_set.add((fq, fy - 1))  # prior year same quarter (YoY)

    # Find all Q_/FY____ patterns in the output
    pattern = re.compile(r'(Q[1-4])\s+FY(\d{4})')

    def _check_label(m):
        fq = m.group(1)
        fy = int(m.group(2))
        if (fq, fy) in valid_set:
            return m.group(0)  # valid — keep as-is

        # Invalid label — try to find a valid period with the same quarter
        for vfq, vfy in valid_set:
            if vfq == fq and abs(vfy - fy) == 1:
                # Likely off-by-one FY error
                return f"{vfq} FY{vfy}"
        return m.group(0)

    text = pattern.sub(_check_label, text)

    return text


def _strip_long_quotes(text, max_words=10):
    """Remove quotation marks from any quoted passage exceeding max_words."""
    def _replace(m):
        content = m.group(1)
        if len(content.split()) > max_words:
            return content
        return m.group(0)
    text = re.sub(r'\u201c([^\u201d]+)\u201d', _replace, text)
    text = re.sub(r'"([^"]+)"', _replace, text)
    return text


def _strip_placeholders(text):
    """Remove lines/sentences containing placeholder patterns that indicate
    the LLM couldn't find the real figure (e.g. $XX.XB, $___, approximately ___)."""
    placeholder_re = re.compile(
        r'\$[Xx_]{2,}'           # $XX.XB, $XXX, $___
        r'|___+'                 # bare underscores used as blanks
        r'|approximately\s+___'  # "approximately ___"
        r'|\b[Xx]{2,}\.[Xx]+[BbMm]\b'  # XX.XB, XX.XM
        r'|\$\s*\.\s*\.\s*\.'   # $...
        r'|\[blank\]'           # [blank] placeholder
    )
    lines = text.split('\n')
    cleaned = []
    for line in lines:
        if placeholder_re.search(line):
            continue
        cleaned.append(line)
    return '\n'.join(cleaned)


def _strip_not_disclosed(text):
    """Clean 'not separately disclosed' / 'not available' / 'not disclosed'
    from output. For table rows: blank out affected cells, then drop rows
    where ALL value cells (columns after the first) are empty. For prose:
    remove the clause."""
    nd_re = re.compile(
        r'not separately disclosed\b[^|]*'
        r'|not available\b[^|]*'
        r'|not disclosed\b[^|]*',
        re.IGNORECASE,
    )

    lines = text.split('\n')
    cleaned = []
    for line in lines:
        if line.strip().startswith('|'):
            # Table row — blank out cells containing the phrase
            cells = line.strip().split('|')
            new_cells = []
            for ci, c in enumerate(cells):
                if nd_re.search(c):
                    new_cells.append(' ')
                else:
                    new_cells.append(c)
            # Check if it's a separator row (keep it)
            inner = [c.strip() for c in new_cells[1:-1]]
            is_sep = all(re.match(r'^:?-+:?$', c) for c in inner if c)
            if is_sep:
                cleaned.append(line)
                continue
            # Drop row if ALL value cells (index 2:-1) are blank
            value_cells = [c.strip() for c in new_cells[2:-1]]
            if value_cells and all(c == '' for c in value_cells):
                continue
            cleaned.append('|'.join(new_cells))
        else:
            # Prose — remove clauses
            line = nd_re.sub('', line)
            line = re.sub(r',\s*,', ',', line)
            line = re.sub(r',\s*\.', '.', line)
            line = re.sub(r'\s{2,}', ' ', line)
            cleaned.append(line)
    return '\n'.join(cleaned)


# ==================================================================
# Generate reports via sectioned LLM calls
# ==================================================================

def generate_report(tenq_form_id, current_tx_form_id, prior_tx_form_id,
                    model="deepseek-chat", provider="deepseek",
                    condensed=False):
    """Point 3: 10-Q (or 10-K) vs. Earnings Call — 3 sectioned calls.
    If condensed=True, skip executive summary and use shorter word targets."""
    tenq = load_10q(tenq_form_id)
    current_tx = load_transcript(current_tx_form_id)
    prior_tx = load_transcript(prior_tx_form_id) if prior_tx_form_id else None

    filing_label = tenq.get("formType") or "10-Q"

    # Extract canonical speaker names from transcripts
    tx_ids = [current_tx_form_id]
    if prior_tx_form_id:
        tx_ids.append(prior_tx_form_id)
    speaker_info = _extract_speaker_names(*tx_ids)
    speaker_roster = _fix_firm_names(_format_speaker_roster(speaker_info))
    canonical_names = speaker_info["all_names"]

    # Build period reference block so LLM uses correct fiscal labels
    cur_fy = tenq['fiscalYear']
    period_ref_lines = [
        "=== PERIOD REFERENCE — USE THESE EXACT LABELS ===",
        f"Current quarter: {tenq['fiscalQuarter']} FY{cur_fy} (Quarter ending {tenq['quarterEndHuman']})",
    ]
    if prior_tx:
        period_ref_lines.append(
            f"Prior quarter: {prior_tx['fiscalQuarter']} FY{prior_tx['fiscalYear']} (Quarter ending {prior_tx['quarterEndHuman']})"
        )
    period_ref_lines.append(
        f"Prior-year same quarter: {tenq['fiscalQuarter']} FY{cur_fy - 1} (for YoY comparisons)"
    )
    period_ref_lines.append(
        "Do NOT derive fiscal year from calendar year. Use ONLY the labels above."
    )
    period_ref = "\n".join(period_ref_lines)

    # Build user content (same for all calls)
    parts = [
        f"=== {speaker_roster} ===\n\n",
        f"{period_ref}\n\n",
        f"=== DOCUMENT A: {filing_label} FILING ===\n"
        f"Company: {tenq['company']}  |  {tenq['fiscalQuarter']} FY{tenq['fiscalYear']}  "
        f"|  Quarter Ending: {tenq['quarterEndHuman']}\n\n"
        f"{tenq['full_text']}",
        f"\n\n\n=== DOCUMENT B: CURRENT QUARTER EARNINGS CALL TRANSCRIPT ===\n"
        f"Company: {current_tx['company']}  |  {current_tx['fiscalQuarter']} FY{current_tx['fiscalYear']}  "
        f"|  Quarter Ending: {current_tx['quarterEndHuman']}\n\n"
        f"## PREPARED REMARKS\n\n{current_tx['prepared_text']}\n\n"
        f"## Q&A\n\n{current_tx['qa_text']}",
    ]
    if prior_tx:
        parts.append(
            f"\n\n\n=== DOCUMENT C: PRIOR QUARTER EARNINGS CALL TRANSCRIPT ===\n"
            f"Company: {prior_tx['company']}  |  {prior_tx['fiscalQuarter']} FY{prior_tx['fiscalYear']}  "
            f"|  Quarter Ending: {prior_tx['quarterEndHuman']}\n\n"
            f"## PREPARED REMARKS\n\n{prior_tx['prepared_text']}\n\n"
            f"## Q&A\n\n{prior_tx['qa_text']}"
        )
    user_content = "".join(parts)

    print(
        f"Provider: {provider}   Model: {model}   "
        f"Context size: {len(user_content):,} chars "
        f"(~{len(user_content) // 4:,} tokens est.)"
    )
    print(f"  Canonical speakers: {len(canonical_names)} names extracted")

    # Tell the prompt what kind of filing it's analyzing so the LLM labels
    # management-vs-filing comparisons correctly.
    p3_exec = _P3_EXEC_SUMMARY.replace("{filing_label}", filing_label)
    p3_g1 = _P3_GROUP1.replace("{filing_label}", filing_label)
    p3_g2 = _P3_GROUP2.replace("{filing_label}", filing_label)
    p3_g3 = _P3_GROUP3.replace("{filing_label}", filing_label)

    if condensed:
        # For older filings: skip exec summary, reduce word targets
        condense_note = (
            "\nIMPORTANT: This is a prior-period filing included for year-ago context. "
            "Be concise — use SOFT WORD TARGET: 300-400 words for this section. "
            "Focus only on comparison-relevant datapoints.\n"
        )
        p3_g1 = p3_g1.replace("SOFT WORD TARGET: 500-650 words total.", condense_note)
        p3_g2 = p3_g2.replace("SOFT WORD TARGET: 500-650 words total.", condense_note)
        p3_g3 = p3_g3.replace("SOFT WORD TARGET: 500-650 words total.", condense_note)

    # Sectioned calls — run all LLM calls in parallel for speed
    print("  Running all sections in parallel ...")
    futures = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        if not condensed:
            futures["s0"] = pool.submit(
                _call_llm, p3_exec, user_content, model, provider, canonical_names
            )
        futures["s1"] = pool.submit(
            _call_llm, p3_g1, user_content, model, provider, canonical_names
        )
        futures["s2"] = pool.submit(
            _call_llm, p3_g2, user_content, model, provider, canonical_names
        )
        futures["s3"] = pool.submit(
            _call_llm, p3_g3, user_content, model, provider, canonical_names
        )
        # Chart extraction calls — also parallel
        if not condensed:
            futures["metrics"] = pool.submit(
                _extract_headline_metrics, user_content, model, provider
            )
            futures["breakdown"] = pool.submit(
                _extract_revenue_breakdown, user_content, model, provider
            )

        # Collect results as they complete
        for name, fut in futures.items():
            try:
                fut.result()  # wait for completion
                print(f"    {name} done")
            except Exception as e:
                print(f"    {name} failed: {e}")

    if not condensed:
        s0 = futures["s0"].result()
    s1 = futures["s1"].result()
    s2 = futures["s2"].result()
    s3 = futures["s3"].result()

    headline = (
        f"# Quarter Ending {tenq['quarterEndHuman']} "
        f"{filing_label} vs. Earnings Call Analysis"
    )

    # Generate charts from the extracted data (matplotlib is fast, no need to parallelize)
    chart_md = ""
    if not condensed:
        safe_company = re.sub(r"[^a-zA-Z0-9]", "_",
                              tenq.get("company") or "Company").strip("_")
        chart_path = os.path.join(ROOT_DIR, f"chart_headline_{safe_company}.png")
        try:
            metrics = futures["metrics"].result()
            if _generate_headline_chart(metrics, tenq.get("company") or "", chart_path):
                chart_md = f"![Headline Metrics Snapshot]({chart_path})\n\n"
        except Exception:
            pass

        rev_chart_path = os.path.join(
            ROOT_DIR, f"chart_revenue_breakdown_{safe_company}.png"
        )
        try:
            breakdown = futures["breakdown"].result()
            if _generate_revenue_breakdown_chart(
                breakdown, tenq.get("company") or "", rev_chart_path
            ):
                chart_md = (
                    f"![Revenue Breakdown by Segment]({rev_chart_path})\n\n"
                    + chart_md
                )
        except Exception:
            pass

    if condensed:
        report = f"{headline}\n\n{chart_md}{s1}\n\n{s2}\n\n{s3}"
    else:
        report = f"{headline}\n\n{chart_md}{s0}\n\n{s1}\n\n{s2}\n\n{s3}"

    # Validate period labels against input metadata
    valid_periods = [
        (tenq["periodOfReport"], tenq["fiscalQuarter"], tenq["fiscalYear"]),
        (current_tx["periodOfReport"], current_tx["fiscalQuarter"], current_tx["fiscalYear"]),
    ]
    if prior_tx:
        valid_periods.append(
            (prior_tx["periodOfReport"], prior_tx["fiscalQuarter"], prior_tx["fiscalYear"])
        )
    report = _validate_period_labels(report, valid_periods)

    return report, tenq, current_tx, prior_tx


def generate_point4(current_tx_form_id, prior_tx_form_id,
                    model="deepseek-chat", provider="deepseek"):
    """Point 4: Comparative two-call analysis — 3 sectioned calls."""
    current_tx = load_transcript(current_tx_form_id)
    prior_tx = load_transcript(prior_tx_form_id)

    # Extract canonical speaker names from both transcripts
    speaker_info = _extract_speaker_names(current_tx_form_id, prior_tx_form_id)
    speaker_roster = _fix_firm_names(_format_speaker_roster(speaker_info))
    canonical_names = speaker_info["all_names"]

    fmt = dict(
        current_q=current_tx["fiscalQuarter"],
        current_fy=current_tx["fiscalYear"],
        current_date=current_tx["quarterEndHuman"],
        prior_q=prior_tx["fiscalQuarter"],
        prior_fy=prior_tx["fiscalYear"],
        prior_date=prior_tx["quarterEndHuman"],
    )

    cur_fy = current_tx['fiscalYear']
    prior_fy = prior_tx['fiscalYear']
    period_ref = (
        f"=== PERIOD REFERENCE — USE THESE EXACT LABELS ===\n"
        f"Prior quarter: {prior_tx['fiscalQuarter']} FY{prior_fy} "
        f"(Quarter ending {prior_tx['quarterEndHuman']})\n"
        f"Current quarter: {current_tx['fiscalQuarter']} FY{cur_fy} "
        f"(Quarter ending {current_tx['quarterEndHuman']})\n"
        f"Prior-year current quarter: {current_tx['fiscalQuarter']} FY{cur_fy - 1} (for YoY comparisons)\n"
        f"Prior-year prior quarter: {prior_tx['fiscalQuarter']} FY{prior_fy - 1} (for YoY comparisons)\n"
        f"Do NOT derive fiscal year from calendar year. Use ONLY the labels above."
    )

    user_content = (
        f"=== {speaker_roster} ===\n\n"
        f"{period_ref}\n\n"
        f"=== DOCUMENT A: PRIOR QUARTER EARNINGS CALL TRANSCRIPT ===\n"
        f"Company: {prior_tx['company']}  |  {prior_tx['fiscalQuarter']} FY{prior_tx['fiscalYear']}  "
        f"|  Quarter Ending: {prior_tx['quarterEndHuman']}\n\n"
        f"## PREPARED REMARKS\n\n{prior_tx['prepared_text']}\n\n"
        f"## Q&A\n\n{prior_tx['qa_text']}\n\n\n"
        f"=== DOCUMENT B: CURRENT QUARTER EARNINGS CALL TRANSCRIPT ===\n"
        f"Company: {current_tx['company']}  |  {current_tx['fiscalQuarter']} FY{current_tx['fiscalYear']}  "
        f"|  Quarter Ending: {current_tx['quarterEndHuman']}\n\n"
        f"## PREPARED REMARKS\n\n{current_tx['prepared_text']}\n\n"
        f"## Q&A\n\n{current_tx['qa_text']}"
    )

    print(
        f"[Point 4] Provider: {provider}   Model: {model}   "
        f"Context size: {len(user_content):,} chars "
        f"(~{len(user_content) // 4:,} tokens est.)"
    )
    print(f"  Canonical speakers: {len(canonical_names)} names extracted")

    print("  Running all Point 4 sections in parallel ...")
    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(_call_llm, _P4_GROUP1.format(**fmt), user_content, model, provider, canonical_names)
        f2 = pool.submit(_call_llm, _P4_GROUP2.format(**fmt), user_content, model, provider, canonical_names)
        f3 = pool.submit(_call_llm, _P4_GROUP3.format(**fmt), user_content, model, provider, canonical_names)
    s1, s2, s3 = f1.result(), f2.result(), f3.result()
    print("  All Point 4 sections done")

    headline = (
        f"# Comparative Analysis: Quarter Ending {prior_tx['quarterEndHuman']} "
        f"vs. Quarter Ending {current_tx['quarterEndHuman']} Calls"
    )
    report = f"{headline}\n\n{s1}\n\n{s2}\n\n{s3}"

    # Validate period labels against input metadata
    valid_periods = [
        (current_tx["periodOfReport"], current_tx["fiscalQuarter"], current_tx["fiscalYear"]),
        (prior_tx["periodOfReport"], prior_tx["fiscalQuarter"], prior_tx["fiscalYear"]),
    ]
    report = _validate_period_labels(report, valid_periods)

    return report, current_tx, prior_tx


def generate_point6(current_tx_form_id,
                    model="deepseek-chat", provider="deepseek"):
    """Point 6: Single call insights — 3 sectioned calls."""
    current_tx = load_transcript(current_tx_form_id)

    # Extract canonical speaker names
    speaker_info = _extract_speaker_names(current_tx_form_id)
    speaker_roster = _fix_firm_names(_format_speaker_roster(speaker_info))
    canonical_names = speaker_info["all_names"]

    p6_fy = current_tx['fiscalYear']
    period_ref = (
        f"=== PERIOD REFERENCE — USE THESE EXACT LABELS ===\n"
        f"This call: {current_tx['fiscalQuarter']} FY{p6_fy} "
        f"(Quarter ending {current_tx['quarterEndHuman']})\n"
        f"Prior-year same quarter: {current_tx['fiscalQuarter']} FY{p6_fy - 1} (for YoY comparisons)\n"
        f"Do NOT derive fiscal year from calendar year. Use ONLY the labels above."
    )

    user_content = (
        f"=== {speaker_roster} ===\n\n"
        f"{period_ref}\n\n"
        f"=== EARNINGS CALL TRANSCRIPT ===\n"
        f"Company: {current_tx['company']}  |  {current_tx['fiscalQuarter']} FY{current_tx['fiscalYear']}  "
        f"|  Quarter Ending: {current_tx['quarterEndHuman']}\n\n"
        f"## PREPARED REMARKS\n\n{current_tx['prepared_text']}\n\n"
        f"## Q&A\n\n{current_tx['qa_text']}"
    )

    print(
        f"[Point 6] Provider: {provider}   Model: {model}   "
        f"Context size: {len(user_content):,} chars "
        f"(~{len(user_content) // 4:,} tokens est.)"
    )
    print(f"  Canonical speakers: {len(canonical_names)} names extracted")

    print("  Running all Point 6 sections in parallel ...")
    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(_call_llm, _P6_GROUP1, user_content, model, provider, canonical_names)
        f2 = pool.submit(_call_llm, _P6_GROUP2, user_content, model, provider, canonical_names)
        f3 = pool.submit(_call_llm, _P6_GROUP3, user_content, model, provider, canonical_names)
    s1, s2, s3 = f1.result(), f2.result(), f3.result()
    print("  All Point 6 sections done")

    headline = f"# Quarter Ending {current_tx['quarterEndHuman']} Call Insights"
    report = f"{headline}\n\n{s1}\n\n{s2}\n\n{s3}"

    # Validate period labels against input metadata
    valid_periods = [
        (current_tx["periodOfReport"], current_tx["fiscalQuarter"], current_tx["fiscalYear"]),
    ]
    report = _validate_period_labels(report, valid_periods)

    return report, current_tx


# ==================================================================
# Markdown → DOCX conversion (matches reference doc styling)
# ==================================================================

def md_to_docx(md_sections, docx_path, company):
    """
    Convert one or more markdown sections into a single DOCX document.

    Args:
        md_sections: list of dicts, each with keys:
            - "md_text": the markdown content
            - "subtitle": section subtitle
            - "quarter_dates": date range string
        docx_path: output file path
        company: company display name
    """
    NAVY = RGBColor(0x1F, 0x38, 0x64)
    BLUE = RGBColor(0x2E, 0x74, 0xB5)
    DARK_GRAY = RGBColor(0x40, 0x40, 0x40)
    MID_GRAY = RGBColor(0x59, 0x59, 0x59)
    LIGHT_GRAY = RGBColor(0x7F, 0x7F, 0x7F)
    WHITE = RGBColor(0xFF, 0xFF, 0xFF)

    doc = Document()

    # -- Styles --
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.space_before = Pt(2)

    for level, sz in [("Heading 1", 32), ("Heading 2", 26)]:
        sty = doc.styles[level]
        rpr = sty._element.find(qn("w:rPr"))
        if rpr is None:
            rpr = parse_xml(f"<w:rPr {nsdecls('w')}/>")
            sty._element.append(rpr)
        for tag in ("w:color",):
            el = rpr.find(qn(tag))
            if el is None:
                el = parse_xml(f'<w:color {nsdecls("w")} w:val="2E74B5"/>')
                rpr.append(el)
            else:
                el.set(qn("w:val"), "2E74B5")
        for tag, val in [("w:sz", str(sz)), ("w:szCs", str(sz))]:
            el = rpr.find(qn(tag))
            if el is None:
                el = parse_xml(f'<{tag} {nsdecls("w")} w:val="{val}"/>')
                rpr.append(el)
            else:
                el.set(qn("w:val"), val)

    # -- Helper: add a title block --
    def _title(text, size, color, bold=False, align=None):
        p = doc.add_paragraph()
        run = p.add_run(text)
        run.font.size = size
        run.font.color.rgb = color
        run.bold = bold
        if align:
            p.alignment = align

    # -- Parse markdown --
    def _rich(paragraph, text):
        parts = re.split(r"(\*\*.*?\*\*)", text)
        for part in parts:
            if part.startswith("**") and part.endswith("**"):
                run = paragraph.add_run(part[2:-2])
                run.bold = True
            else:
                paragraph.add_run(part)

    def _bullet(paragraph):
        pPr = paragraph._element.get_or_add_pPr()
        numPr = parse_xml(
            f'<w:numPr {nsdecls("w")}>'
            f'  <w:ilvl w:val="0"/>'
            f'  <w:numId w:val="1"/>'
            f'</w:numPr>'
        )
        pPr.append(numPr)

    def _shade_cell(cell, fill):
        tc = cell._element
        tcPr = tc.find(qn("w:tcPr"))
        if tcPr is None:
            tcPr = parse_xml(f"<w:tcPr {nsdecls('w')}/>")
            tc.insert(0, tcPr)
        shd = parse_xml(
            f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="{fill}"/>'
        )
        tcPr.append(shd)

    def _add_table(table_lines):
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
        col_w = Inches(6.5) // n_cols
        for col in table.columns:
            for cell in col.cells:
                cell.width = col_w
        for ri, row_data in enumerate(rows):
            for ci, cell_text in enumerate(row_data):
                if ci >= n_cols:
                    continue
                cell = table.cell(ri, ci)
                cell.text = ""
                p = cell.paragraphs[0]
                p.paragraph_format.space_before = Pt(2)
                p.paragraph_format.space_after = Pt(2)
                # Render bold markers in cell text
                cell_parts = re.split(r"(\*\*.*?\*\*)", cell_text)
                for cp in cell_parts:
                    if cp.startswith("**") and cp.endswith("**"):
                        run = p.add_run(cp[2:-2])
                        run.bold = True
                    else:
                        run = p.add_run(cp)
                    run.font.size = Pt(10)
                    run.font.name = "Calibri"
                    if ri == 0:
                        run.bold = True
                        run.font.color.rgb = WHITE
                if ri == 0:
                    _shade_cell(cell, "1F3864")
                else:
                    if ci == 0:
                        for run in p.runs:
                            run.bold = True
                    if ri % 2 == 0:
                        _shade_cell(cell, "F2F2F2")
        # Borders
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
        doc.add_paragraph()

    def _clean_heading(text):
        """Strip markdown bold/italic markers that leak into headings."""
        # Full-line bold/italic: **text**, __text__, *text*, _text_
        text = re.sub(r"^\*\*(.+?)\*\*$", r"\1", text.strip())
        text = re.sub(r"^__(.+?)__$", r"\1", text)
        text = re.sub(r"^\*(.+?)\*$", r"\1", text)
        text = re.sub(r"^_(.+?)_$", r"\1", text)
        # Inline bold/italic inside heading (e.g. "Capital Return **&** Deployment")
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"\1", text)
        return text.strip()

    # -- Parse and render each section --
    def _render_md(md_text):
        """Parse markdown text and append content to the document."""
        lines = md_text.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i]

            # Render markdown H1 as a document heading (section divider)
            if line.startswith("# ") and not line.startswith("## "):
                doc.add_heading(_clean_heading(line[2:]), level=1)
                i += 1
                continue

            if line.startswith("## "):
                doc.add_heading(_clean_heading(line[3:]), level=1)
                i += 1
                continue

            if line.startswith("### "):
                doc.add_heading(_clean_heading(line[4:]), level=2)
                i += 1
                continue

            if line.startswith("|"):
                tbl_lines = []
                while i < len(lines) and lines[i].strip().startswith("|"):
                    tbl_lines.append(lines[i].strip())
                    i += 1
                _add_table(tbl_lines)
                continue

            # Inline image: ![alt](path) on its own line — embed centered.
            img_match = re.match(r'^\s*!\[[^\]]*\]\(([^)]+)\)\s*$', line)
            if img_match:
                img_path = img_match.group(1)
                if os.path.exists(img_path):
                    try:
                        doc.add_picture(img_path, width=Inches(6.0))
                        doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                    except Exception as e:
                        print(f"  [docx] could not embed {img_path}: {e}")
                i += 1
                continue

            # Handle bullets: both "- " and "* " (with any number of spaces)
            bullet_match = re.match(r'^(\*|-)\s+', line)
            if bullet_match:
                p = doc.add_paragraph(style="List Paragraph")
                _bullet(p)
                _rich(p, line[bullet_match.end():].strip())
                i += 1
                continue

            stripped = line.strip()
            if stripped:
                p = doc.add_paragraph()
                _rich(p, stripped)
            i += 1

    # Single title block at the top
    _title("EARNINGS CALL ANALYSIS", Pt(10), BLUE, bold=True,
           align=WD_ALIGN_PARAGRAPH.LEFT)
    _title(company, Pt(22), NAVY, bold=True)
    _title(md_sections[0]["subtitle"], Pt(14), DARK_GRAY)
    _title(md_sections[0]["quarter_dates"], Pt(10), MID_GRAY)
    doc.add_paragraph()

    # Render all sections continuously (H1 headings from markdown provide separation)
    for sec in md_sections:
        _render_md(sec["md_text"])

    # -- Footer --
    doc.add_paragraph()
    fp = doc.add_paragraph()
    run = fp.add_run(
        "Prepared for internal review. Figures reflect management-reported "
        "results from the respective filings and earnings call."
    )
    run.font.size = Pt(9)
    run.font.color.rgb = LIGHT_GRAY
    run.font.italic = True

    # -- Margins --
    for section in doc.sections:
        section.top_margin = Inches(1.0)
        section.bottom_margin = Inches(1.0)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    doc.save(docx_path)
    print(f"Wrote {docx_path}")


# ==================================================================
# Cross-section deduplication
# ==================================================================

def _dedup_across_sections(md_parts):
    """Remove duplicate bullet lines and near-duplicate paragraphs that
    appear in earlier sections.  Keeps the first occurrence; strips later
    repeats.  Headings, table rows, and blank lines are never removed."""
    seen_bullets = set()      # exact-match dedup for bullet lines
    seen_paragraphs = set()   # exact-match dedup for non-bullet prose blocks

    cleaned_parts = []
    for part in md_parts:
        lines = part.split('\n')
        out_lines = []
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()

            # Always keep: blank lines, headings, table rows, separators
            if (not stripped
                    or stripped.startswith('#')
                    or stripped.startswith('|')
                    or stripped.startswith('---')):
                out_lines.append(line)
                i += 1
                continue

            # Bullet lines: dedup by normalized content
            if stripped.startswith('- '):
                key = stripped.lower().strip()
                if key in seen_bullets:
                    i += 1
                    continue
                seen_bullets.add(key)
                out_lines.append(line)
                i += 1
                continue

            # Regular paragraph: collect contiguous non-blank non-heading lines
            para_lines = []
            while i < len(lines):
                l = lines[i].strip()
                if not l or l.startswith('#') or l.startswith('|') or l.startswith('- '):
                    break
                para_lines.append(l)
                i += 1
            para_text = ' '.join(para_lines).lower().strip()
            if para_text in seen_paragraphs:
                continue
            seen_paragraphs.add(para_text)
            out_lines.extend(lines[i - len(para_lines):i])

        cleaned_parts.append('\n'.join(out_lines))
    return cleaned_parts


# ==================================================================
# Markdown → semantic HTML conversion
# ==================================================================

def md_to_html(md_text):
    """Convert markdown report to semantic HTML with proper structure.

    Produces HTML with:
      <section> wrapping each major section (H1/H2 blocks)
      <p><strong> for bold text
      <ul><li><p> for bullet lists
      <table><colgroup> for data tables
    """
    lines = md_text.splitlines()
    out = []
    i = 0
    in_section = False
    in_ul = False

    def _close_ul():
        nonlocal in_ul
        if in_ul:
            out.append("</ul>")
            in_ul = False

    def _close_section():
        nonlocal in_section
        _close_ul()
        if in_section:
            out.append("</section>")
            in_section = False

    def _inline_format(text):
        """Convert inline markdown (bold, italic) to HTML."""
        # Bold: **text** → <strong>text</strong>
        text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
        # Italic: *text* → <em>text</em>
        text = re.sub(r'(?<!\w)\*(.+?)\*(?!\w)', r'<em>\1</em>', text)
        return text

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Blank line
        if not stripped:
            _close_ul()
            i += 1
            continue

        # H1: # Heading → <section><h1>
        if stripped.startswith("# ") and not stripped.startswith("## "):
            _close_section()
            in_section = True
            heading = _clean_heading_text(stripped[2:])
            out.append(f'<section>')
            out.append(f'  <h1>{heading}</h1>')
            i += 1
            continue

        # H2: ## Heading → <h2> within current section
        if stripped.startswith("## "):
            _close_ul()
            heading = _clean_heading_text(stripped[3:])
            if not in_section:
                in_section = True
                out.append('<section>')
            out.append(f'  <h2>{heading}</h2>')
            i += 1
            continue

        # H3: ### Heading → <h3>
        if stripped.startswith("### "):
            _close_ul()
            heading = _clean_heading_text(stripped[4:])
            if not in_section:
                in_section = True
                out.append('<section>')
            out.append(f'  <h3>{heading}</h3>')
            i += 1
            continue

        # Horizontal rule: ---
        if stripped == "---":
            _close_section()
            out.append('<hr />')
            i += 1
            continue

        # Table: | ... |
        if stripped.startswith("|"):
            _close_ul()
            tbl_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            out.append(_table_to_html(tbl_lines))
            continue

        # Inline image: ![alt](src)
        img_match = re.match(r'^!\[([^\]]*)\]\(([^)]+)\)\s*$', stripped)
        if img_match:
            _close_ul()
            alt = img_match.group(1)
            src = img_match.group(2)
            out.append(
                f'  <p><img src="{src}" alt="{alt}" '
                f'style="max-width:100%;height:auto"/></p>'
            )
            i += 1
            continue

        # Bullet: - text
        bullet_match = re.match(r'^(\*|-)\s+', stripped)
        if bullet_match:
            if not in_ul:
                in_ul = True
                out.append("  <ul>")
            content = _inline_format(stripped[bullet_match.end():])
            out.append(f"    <li><p>{content}</p></li>")
            i += 1
            continue

        # Regular paragraph
        _close_ul()
        content = _inline_format(stripped)
        out.append(f"  <p>{content}</p>")
        i += 1

    _close_section()
    return "\n".join(out)


def _clean_heading_text(text):
    """Strip markdown bold/italic markers from heading text."""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text.strip())
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\w)\*(.+?)\*(?!\w)", r"\1", text)
    text = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", text)
    return text.strip()


def _table_to_html(table_lines):
    """Convert markdown pipe table to semantic HTML table with colgroup."""
    rows = []
    for tl in table_lines:
        cells = [c.strip() for c in tl.strip("|").split("|")]
        if all(re.match(r"^:?-+:?$", c) for c in cells):
            continue  # separator row
        rows.append(cells)
    if not rows:
        return ""

    n_cols = len(rows[0])
    parts = ["  <table>"]
    # colgroup
    parts.append("    <colgroup>")
    for _ in range(n_cols):
        parts.append(f'      <col style="width: {100 // n_cols}%" />')
    parts.append("    </colgroup>")

    # thead (first row)
    parts.append("    <thead>")
    parts.append("      <tr>")
    for cell in rows[0]:
        cell_html = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', cell)
        parts.append(f"        <th>{cell_html}</th>")
    parts.append("      </tr>")
    parts.append("    </thead>")

    # tbody
    if len(rows) > 1:
        parts.append("    <tbody>")
        for row in rows[1:]:
            parts.append("      <tr>")
            for ci, cell in enumerate(row):
                if ci >= n_cols:
                    continue
                cell_html = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', cell)
                parts.append(f"        <td>{cell_html}</td>")
            parts.append("      </tr>")
        parts.append("    </tbody>")

    parts.append("  </table>")
    return "\n".join(parts)


# ==================================================================
# Main
# ==================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Compare a company's latest 10-Q with its earnings call transcript."
    )
    parser.add_argument(
        "company",
        help="Company name (case-insensitive partial match, e.g. 'Apple', 'Microsoft')",
    )
    parser.add_argument(
        "--model", default=None,
        help="Model name (default: deepseek-chat for deepseek, gpt-4o for openai)",
    )
    parser.add_argument(
        "--provider", default="deepseek", choices=list(PROVIDERS.keys()),
        help="LLM provider: deepseek or openai (default: deepseek)",
    )
    parser.add_argument(
        "--mode", default="all", choices=["point3", "point4", "point6", "all"],
        help="Which analysis to run: point3 (10-Q vs transcript), point4 (two calls compared), "
             "point6 (single call insights), or all (default: all)",
    )
    parser.add_argument(
        "--year", type=int, default=None,
        help="Fiscal year to target (e.g. 2026). Filters to this quarter only.",
    )
    parser.add_argument(
        "--quarter", default=None, choices=["Q1", "Q2", "Q3", "Q4"],
        help="Fiscal quarter to target (e.g. Q3). Requires --year.",
    )
    args = parser.parse_args()

    if args.quarter and not args.year:
        parser.error("--quarter requires --year")

    provider = args.provider
    model = args.model or PROVIDERS[provider]["default_model"]

    # 1. Auto-discover filings — returns ALL 10-Q/10-K filings with matching
    # transcripts plus the two newest transcripts for point4 / point6.
    discovery = find_filings(args.company)
    company_name = discovery["company_display"]

    # 2. If --year / --quarter given, narrow discovery to that quarter.
    if args.year:
        target_fy = args.year
        target_fq = args.quarter  # may be None (meaning all quarters in that year)

        # Filter point3 filings
        filtered_filings = [
            f for f in discovery["filings"]
            if f["filing_fy"] == target_fy
            and (target_fq is None or f["filing_fq"] == target_fq)
        ]
        if not filtered_filings:
            avail = ", ".join(
                f"{f['filing_fq']} FY{f['filing_fy']}" for f in discovery["filings"]
            )
            fq_label = f" {target_fq}" if target_fq else ""
            print(
                f"No filing found for{fq_label} FY{target_fy}. "
                f"Available: {avail}"
            )
            sys.exit(1)
        discovery["filings"] = filtered_filings

        # Find the targeted transcript for point4/point6
        with driver.session(database=NEO4J_DATABASE) as s:
            all_tx = s.run(
                """
                MATCH (f:Form)
                WHERE f.formType = 'Transcript'
                  AND any(n IN f.names WHERE toLower(n) CONTAINS toLower($name))
                RETURN f.formId AS formId, f.fiscalYear AS fy,
                       f.fiscalQuarter AS fq, f.periodOfReport AS period
                ORDER BY f.periodOfReport DESC
                """,
                name=args.company.strip(),
            ).data()

        target_tx = [
            t for t in all_tx
            if t["fy"] == target_fy
            and (target_fq is None or t["fq"] == target_fq)
        ]
        if target_tx:
            discovery["latest_tx_id"] = target_tx[0]["formId"]
            # Prior = next transcript older than the targeted one
            target_period = target_tx[0]["period"]
            prior = next(
                (t for t in all_tx if t["period"] < target_period), None
            )
            discovery["latest_prior_tx_id"] = prior["formId"] if prior else None
        else:
            fq_label = f" {target_fq}" if target_fq else ""
            print(f"No transcript found for{fq_label} FY{target_fy}.")
            sys.exit(1)

        fq_label = f" {target_fq}" if target_fq else ""
        print(f"Filtered to{fq_label} FY{target_fy}\n")
    safe_name = re.sub(r"[^a-zA-Z0-9]", "_", company_name).strip("_")

    modes = [args.mode] if args.mode != "all" else ["point3", "point4", "point6"]

    # Collect all markdown sections and docx sections for combined output
    all_md_parts = []
    docx_sections = []

    # For the final DOCX filename we use the newest filing's (fq, fy) if any,
    # else the latest transcript.
    latest_fq = latest_fy = None

    for mode in modes:
        print(f"\n{'='*60}")
        print(f"  Running {mode}")
        print(f"{'='*60}\n")

        if mode == "point3":
            # Only generate Point 3 for the LATEST filing (current quarter).
            # Prior-period filings created unauthorized extra sections in the
            # audit reports; the standard requires exactly one section.
            f = discovery["filings"][0]
            print(
                f"\n-- point3 for {f['filing_type']} "
                f"{f['filing_fq']} FY{f['filing_fy']} --"
            )
            report_md, tenq, current_tx, prior_tx = generate_report(
                f["filing_id"], f["current_tx_id"], f["prior_tx_id"],
                model=model, provider=provider,
                condensed=False,
            )
            fq = tenq["fiscalQuarter"]
            fy = tenq["fiscalYear"]
            latest_fq, latest_fy = fq, fy
            print(
                f"Point 3 done  ({len(report_md):,} chars, "
                f"~{len(report_md.split())} words)"
            )

            filing_label = tenq.get("formType") or "10-Q"
            if prior_tx:
                subtitle = (
                    f"{prior_tx['fiscalQuarter']} FY{prior_tx['fiscalYear']} "
                    f"vs. {fq} FY{fy} — {filing_label} vs. Earnings Call Analysis"
                )
                quarter_dates = (
                    f"Quarters ending {prior_tx['quarterEndHuman']} "
                    f"and {tenq['quarterEndHuman']}"
                )
            else:
                subtitle = (
                    f"{fq} FY{fy} — {filing_label} vs. Earnings Call Analysis"
                )
                quarter_dates = f"Quarter ending {tenq['quarterEndHuman']}"

            all_md_parts.append(report_md)
            docx_sections.append({
                "md_text": report_md,
                "subtitle": subtitle,
                "quarter_dates": quarter_dates,
            })

        elif mode == "point4":
            current_tx_id = discovery["latest_tx_id"]
            prior_tx_id = discovery["latest_prior_tx_id"]
            if not prior_tx_id:
                print("Skipping point4: need at least two transcripts.")
                continue
            report_md, current_tx, prior_tx = generate_point4(
                current_tx_id, prior_tx_id, model=model, provider=provider
            )
            fq = current_tx["fiscalQuarter"]
            fy = current_tx["fiscalYear"]
            latest_fq, latest_fy = fq, fy
            print(
                f"Point 4 done  ({len(report_md):,} chars, "
                f"~{len(report_md.split())} words)"
            )

            subtitle = (
                f"{prior_tx['fiscalQuarter']} FY{prior_tx['fiscalYear']} vs. "
                f"{fq} FY{fy} — Comparative Call Analysis"
            )
            quarter_dates = (
                f"Quarters ending {prior_tx['quarterEndHuman']} "
                f"and {current_tx['quarterEndHuman']}"
            )

            all_md_parts.append(report_md)
            docx_sections.append({
                "md_text": report_md,
                "subtitle": subtitle,
                "quarter_dates": quarter_dates,
            })

        elif mode == "point6":
            current_tx_id = discovery["latest_tx_id"]
            report_md, current_tx = generate_point6(
                current_tx_id, model=model, provider=provider
            )
            fq = current_tx["fiscalQuarter"]
            fy = current_tx["fiscalYear"]
            latest_fq, latest_fy = fq, fy
            print(
                f"Point 6 done  ({len(report_md):,} chars, "
                f"~{len(report_md.split())} words)"
            )

            subtitle = f"{fq} FY{fy} — Call Insights"
            quarter_dates = f"Quarter ending {current_tx['quarterEndHuman']}"

            all_md_parts.append(report_md)
            docx_sections.append({
                "md_text": report_md,
                "subtitle": subtitle,
                "quarter_dates": quarter_dates,
            })

    # Deduplicate identical bullets/paragraphs across sections
    all_md_parts = _dedup_across_sections(all_md_parts)
    # Keep docx_sections in sync with deduped markdown
    for i, sec in enumerate(docx_sections):
        sec["md_text"] = all_md_parts[i]

    # Write combined markdown
    combined_md = "\n\n---\n\n".join(all_md_parts)
    md_path = os.path.join(ROOT_DIR, f"analysis_{safe_name}.md")
    with open(md_path, "w") as fh:
        fh.write(combined_md)
    print(
        f"\nWrote {md_path}  ({len(combined_md):,} chars, "
        f"~{len(combined_md.split())} words)"
    )

    # Write combined HTML
    combined_html = md_to_html(combined_md)
    html_path = os.path.join(ROOT_DIR, f"analysis_{safe_name}.html")
    with open(html_path, "w") as fh:
        fh.write(combined_html)
    print(f"Wrote {html_path}")

    # Write combined DOCX
    tag = f"{latest_fq}FY{latest_fy}" if latest_fq and latest_fy else "Analysis"
    docx_path = os.path.join(
        DOWNLOADS_DIR,
        f"{safe_name}_{tag}_Full_Analysis.docx",
    )
    md_to_docx(docx_sections, docx_path, company=company_name)

    driver.close()
    print(f"\nDone! Combined report saved.")


if __name__ == "__main__":
    main()

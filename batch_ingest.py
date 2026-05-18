"""
Batch fetch + ingest script for multiple SEC filings.
Fetches 10-K and 10-Q filings using the fixed XBRL-aware parser,
then ingests each into the Knowledge Graph.

Usage:
    .venv/bin/python batch_ingest.py
"""

import os
import subprocess
import sys
import time

from dotenv import load_dotenv
from neo4j import GraphDatabase

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

PYTHON = os.path.join(ROOT_DIR, ".venv", "bin", "python")

# ============================================================
# FILING DEFINITIONS
# ============================================================
FILINGS = [
    # (ticker, name, cik, cusip6, dir_name,
    #  10k_accession, 10k_fiscal_year,
    #  10q_accession, 10q_fiscal_year, 10q_fiscal_quarter)
    ("nvda", "NVIDIA CORP", "1045810", "045810",
     "nvidia",
     "0001045810-26-000021", "2026",
     "0001045810-25-000230", "2026", "Q3"),

    ("goog", "ALPHABET INC", "1652044", "02079K",
     "alphabet",
     "0001652044-26-000018", "2025",
     "0001652044-25-000091", "2025", "Q3"),

    ("meta", "META PLATFORMS INC", "1326801", "30303M",
     "meta",
     "0001628280-26-003942", "2025",
     "0001628280-25-047240", "2025", "Q3"),

    ("rddt", "REDDIT INC", "1713445", "75734B",
     "reddit",
     "0001713445-26-000022", "2025",
     "0001713445-25-000227", "2025", "Q3"),

    ("crwd", "CROWDSTRIKE HOLDINGS INC", "1535527", "22788C",
     "crowdstrike",
     "0001535527-26-000010", "2026",
     "0001535527-25-000033", "2026", "Q3"),

    ("pltr", "PALANTIR TECHNOLOGIES INC", "1321655", "69608A",
     "palantir",
     "0001321655-26-000011", "2025",
     "0001321655-25-000131", "2025", "Q3"),

    ("lly", "ELI LILLY AND CO", "59478", "532457",
     "eli_lilly",
     "0000059478-26-000013", "2025",
     "0000059478-25-000254", "2025", "Q3"),

    ("amzn", "AMAZON COM INC", "1018724", "023135",
     "amazon",
     "0001018724-26-000004", "2025",
     "0001018724-25-000123", "2025", "Q3"),

    ("asts", "AST SPACEMOBILE INC", "1780312", "00217D",
     "ast_spacemobile",
     "0001780312-26-000006", "2025",
     "0001193125-25-274391", "2025", "Q3"),

    ("axon", "AXON ENTERPRISE INC", "1069183", "05464C",
     "axon",
     "0001628280-26-011360", "2025",
     "0001628280-25-049143", "2025", "Q3"),
]


def run_cmd(args, label):
    """Run a subprocess and stream output."""
    print(f"\n{'='*60}")
    print(f"  {label}")
    print(f"{'='*60}")
    result = subprocess.run(
        args, cwd=ROOT_DIR,
        stdout=sys.stdout, stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"  WARNING: {label} exited with code {result.returncode}")
    return result.returncode


def delete_old_form(form_id):
    """Delete existing form and its children from Neo4j."""
    driver = GraphDatabase.driver(
        os.getenv("NEO4J_URI"),
        auth=(os.getenv("NEO4J_USERNAME"), os.getenv("NEO4J_PASSWORD")),
    )
    db = os.getenv("NEO4J_DATABASE") or "neo4j"
    with driver.session(database=db) as s:
        # Check if form exists
        row = s.run(
            "MATCH (f:Form {formId: $fid}) RETURN f.formId", fid=form_id
        ).single()
        if not row:
            print(f"  Form {form_id} not in KG, skipping delete")
            driver.close()
            return
        # Delete in order: chunks -> subsections -> sections -> form
        s.run("""
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(s:Section)
                  -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(c:Chunk)
            DETACH DELETE c
        """, fid=form_id)
        s.run("""
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(s:Section)
                  -[:HAS_SUBSECTION]->(ss:SubSection)
            DETACH DELETE ss
        """, fid=form_id)
        s.run("""
            MATCH (f:Form {formId: $fid})-[:HAS_SECTION]->(s:Section)
            DETACH DELETE s
        """, fid=form_id)
        s.run("MATCH (f:Form {formId: $fid}) DETACH DELETE f", fid=form_id)
        print(f"  Deleted old form {form_id} from KG")
    driver.close()


def main():
    total = len(FILINGS)
    print(f"Batch ingestion: {total} companies x 2 filings = {total * 2} filings\n")

    for i, (ticker, name, cik, cusip6, dir_name,
            acc_10k, fy_10k,
            acc_10q, fy_10q, fq_10q) in enumerate(FILINGS, 1):

        print(f"\n{'#'*60}")
        print(f"  [{i}/{total}] {name} ({ticker.upper()})")
        print(f"{'#'*60}")

        company_dir = f"data/{dir_name}"
        os.makedirs(os.path.join(ROOT_DIR, company_dir, "form10k"), exist_ok=True)
        os.makedirs(os.path.join(ROOT_DIR, company_dir, "form10q"), exist_ok=True)

        # --- Fetch 10-K ---
        run_cmd([
            PYTHON, "fetch_10k.py",
            "--cik", cik,
            "--accession", acc_10k,
            "--ticker", ticker,
            "--name", name,
            "--cusip6", cusip6,
            "--output-dir", company_dir,
        ], f"Fetch 10-K: {name}")

        # --- Fetch 10-Q ---
        run_cmd([
            PYTHON, "fetch_10q.py",
            "--cik", cik,
            "--accession", acc_10q,
            "--ticker", ticker,
            "--name", name,
            "--cusip6", cusip6,
            "--fiscal-year", fy_10q,
            "--fiscal-quarter", fq_10q,
            "--output-dir", company_dir,
        ], f"Fetch 10-Q: {name}")

        # --- Delete old forms if they exist ---
        # 10-K formId = accession number
        delete_old_form(acc_10k)
        # 10-Q formId = ticker-10q-report_date
        # Derive from accession — we'll search for any matching formId
        driver = GraphDatabase.driver(
            os.getenv("NEO4J_URI"),
            auth=(os.getenv("NEO4J_USERNAME"), os.getenv("NEO4J_PASSWORD")),
        )
        db = os.getenv("NEO4J_DATABASE") or "neo4j"
        with driver.session(database=db) as s:
            rows = s.run("""
                MATCH (f:Form)
                WHERE f.formId STARTS WITH $prefix AND f.formType = '10-Q'
                RETURN f.formId
            """, prefix=f"{ticker}-10q-")
            for r in rows:
                delete_old_form(r["f.formId"])
        driver.close()

        # --- Ingest 10-K ---
        run_cmd([
            PYTHON, "ingest_single.py",
            "--company-dir", company_dir,
            "--form-type", "10-K",
            "--workers", "8",
        ], f"Ingest 10-K: {name}")

        # --- Ingest 10-Q ---
        run_cmd([
            PYTHON, "ingest_single.py",
            "--company-dir", company_dir,
            "--form-type", "10-Q",
            "--workers", "8",
        ], f"Ingest 10-Q: {name}")

        print(f"\n  [{i}/{total}] {name} — DONE")

    print(f"\n{'='*60}")
    print(f"  ALL {total * 2} filings processed!")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()

"""
Knowledge Graph Ingestion Pipeline

For each company row fetched from the DB:
  1. Invoke `kg-injest` Lambda with the 10-Q filing payload.
  2. Invoke `kg-injest` Lambda with the current year Transcript payload.
  2.5 Invoke `kg-injest` Lambda with the previous year Transcript payload.
  3. Invoke `research-content` Lambda.

Run:
    python kg_pipe.py
"""

import json
import sys
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from dotenv import load_dotenv
import boto3

load_dotenv(Path(__file__).resolve().parent.parent / ".env")
from botocore.config import Config

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from DB_cred import get_data

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DB_USER          = "bstlogin"
KG_INGEST_LAMBDA = "kg-ingest"
RESEARCH_LAMBDA  = "research-content"
AWS_REGION       = "ap-southeast-2"

# research-content Lambda can take several minutes (AI analysis + DOCX),
# so set read timeout to 15 minutes to avoid boto3 timing out while Lambda
# is still running.
LAMBDA_CLIENT = boto3.client(
    "lambda",
    region_name=AWS_REGION,
    config=Config(read_timeout=900, retries={"max_attempts": 0}),
)

# ---------------------------------------------------------------------------
# DB query
# Fetches the current 10-Q filing, current transcript, and previous year
# transcript (same company / market / quarter, perioddate ~1 year earlier).
# ---------------------------------------------------------------------------
QUERY = """
SELECT
    s.market,
    s.companyid,
    s.companycod                                                 AS ticker,
    s.companyname                                                AS company_name,
    s.mcap_rank,
    s.isin,
    f.cik                                                        AS cik,
    c.cusip                                                      AS cusip6,
    ir.fiscal_year,
    f.fiscal_period                                              AS fiscal_quarter,
    f.perioddate                                                 AS period_of_report,
    f.filingdate                                                 AS filing_date,
    replace(f.htmlserverpath, 's3://financial-pdf/', '')         AS filing_s3_key,
    replace(f.transcript, 's3://earning-call-transcripts/', '')  AS transcript_s3_key,
    (SELECT ir2.fiscal_year
     FROM bstlogin.interimreport_max ir2
     WHERE ir2.market = c.market
       AND ir2.companyid = c.companyid
       AND ir2.periodending = f2.perioddate
     LIMIT 1)                                                    AS prev_fiscal_year,
    f2.fiscal_period                                             AS prev_fiscal_quarter,
    f2.perioddate                                                AS prev_period_of_report,
    f2.filingdate                                                AS prev_filing_date,
    replace(f2.htmlserverpath, 's3://financial-pdf/', '')        AS prev_filing_s3_key,
    replace(f2.transcript, 's3://earning-call-transcripts/', '') AS prev_transcript_s3_key

FROM bstlogin.financial_url_process f

JOIN bstlogin.selected_100 s
  ON upper(f.market) = upper(s.market) AND f.companyid = s.companyid

JOIN bstlogin.company c
  ON s.market = c.market AND s.companyid = c.companyid

JOIN bstlogin.interimreport_max ir
  ON c.market = ir.market AND c.companyid = ir.companyid AND f.perioddate = ir.periodending

-- previous quarter: same company/market, perioddate ~3 months earlier (QoQ)
JOIN bstlogin.financial_url_process f2
  ON f2.companyid     = c.companyid
 AND upper(f2.market) = upper(f.market)
 AND f2.form_type     = '10-Q'
 AND f2.result_type   = 'Q'
 AND f2.fiscal_period <> 'H'
 AND f2.transcript    IS NOT NULL
 AND f2.perioddate BETWEEN (f.perioddate - INTERVAL '5 months')
                       AND (f.perioddate - INTERVAL '2 months')

WHERE f.form_type    = '10-Q'
  AND f.result_type  = 'Q'
  AND f.fiscal_period <> 'H'
  AND ir.period_type  <> 'H'
  AND replace(f.transcript, 's3://earning-call-transcripts/', '') IS NOT NULL
ORDER BY s.mcap_rank
"""


# ---------------------------------------------------------------------------
# Lambda helpers
# ---------------------------------------------------------------------------

def invoke_lambda(function_name: str, payload: dict) -> dict:
    """Invoke a Lambda synchronously and return the parsed response body."""
    print(f"  -> Invoking {function_name} | payload keys: {list(payload.keys())}")
    response = LAMBDA_CLIENT.invoke(
        FunctionName=function_name,
        InvocationType="RequestResponse",   # synchronous — wait for completion
        Payload=json.dumps(payload).encode(),
    )
    raw = response["Payload"].read()
    result = json.loads(raw)

    status = result.get("statusCode", 200)
    if status not in (200, 201):
        body = result.get("body", raw)
        raise RuntimeError(f"{function_name} returned HTTP {status}: {body}")

    body = result.get("body")
    return json.loads(body) if isinstance(body, str) else result

# ---------------------------------------------------------------------------
# Per-row pipeline
# ---------------------------------------------------------------------------

def process_row(row: dict, idx: int, total: int) -> None:
    market              = row["market"]
    companyid           = row["companyid"]
    ticker              = row["ticker"]
    company_name        = row["company_name"]
    mcap_rank           = int(row["mcap_rank"])
    isin                = str(row["isin"] or "")
    cik                 = str(row["cik"] or "")
    cusip6              = str(row["cusip6"] or "")
    fiscal_year         = int(float(row["fiscal_year"]))   # DB returns float64 e.g. 2026.0
    try:
        prev_fiscal_year = int(float(row["prev_fiscal_year"]))
    except (ValueError, TypeError):
        prev_fiscal_year = fiscal_year - 1
    fiscal_quarter      = row["fiscal_quarter"]
    prev_fiscal_quarter = row["prev_fiscal_quarter"]
    period_of_report    = str(row["period_of_report"])
    filing_date         = str(row["filing_date"])
    filing_s3_key       = row["filing_s3_key"]
    transcript_s3_key   = row["transcript_s3_key"]
    prev_period_of_report  = str(row["prev_period_of_report"])
    prev_filing_date       = str(row["prev_filing_date"])
    prev_filing_s3_key     = row["prev_filing_s3_key"]
    prev_transcript_s3_key = row["prev_transcript_s3_key"]

    label = f"[{idx}/{total}] {ticker} | {company_name} | {fiscal_quarter} FY{fiscal_year} | rank {mcap_rank}"
    print(f"\n{'='*70}")
    print(label)
    print(f"{'='*70}")

    # ------------------------------------------------------------------
    # Step 1 — kg-injest: 10-Q filing
    # ------------------------------------------------------------------
    print(f"\n[Step 1] kg-injest — 10-Q filing")
    invoke_lambda(KG_INGEST_LAMBDA, {
        "s3_bucket":        "financial-pdf",          # static
        "s3_key":           filing_s3_key,
        "form_type":        "10-Q",                   # static
        "ticker":           ticker,
        "company_name":     company_name,
        "cik":              cik,
        "cusip6":           cusip6,
        "fiscal_year":      fiscal_year,
        "fiscal_quarter":   fiscal_quarter,
        "period_of_report": period_of_report,
        "filing_date":      filing_date,
    })
    print(f"  [ok] 10-Q ingested")

    # ------------------------------------------------------------------
    # Step 1.5 — kg-ingest: previous quarter 10-Q filing
    # ------------------------------------------------------------------
    print(f"\n[Step 1.5] kg-ingest — 10-Q filing (prev quarter: {prev_fiscal_quarter} FY{prev_fiscal_year})")
    invoke_lambda(KG_INGEST_LAMBDA, {
        "s3_bucket":        "financial-pdf",          # static
        "s3_key":           prev_filing_s3_key,
        "form_type":        "10-Q",                   # static
        "ticker":           ticker,
        "company_name":     company_name,
        "cik":              cik,
        "cusip6":           cusip6,
        "fiscal_year":      prev_fiscal_year,
        "fiscal_quarter":   prev_fiscal_quarter,
        "period_of_report": prev_period_of_report,
        "filing_date":      prev_filing_date,
    })
    print(f"  [ok] Previous quarter 10-Q ingested")

    # ------------------------------------------------------------------
    # Step 2 — kg-ingest: current Earnings Call Transcript
    # ------------------------------------------------------------------
    print(f"\n[Step 2] kg-ingest — Transcript (current: {fiscal_quarter} FY{fiscal_year})")
    invoke_lambda(KG_INGEST_LAMBDA, {
        "s3_bucket":        "earning-call-transcripts",  # static
        "s3_key":           transcript_s3_key,
        "form_type":        "Transcript",                # static
        "ticker":           ticker,
        "company_name":     company_name,
        "cik":              cik,
        "cusip6":           cusip6,
        "fiscal_year":      fiscal_year,
        "fiscal_quarter":   fiscal_quarter,
        "period_of_report": period_of_report,
    })
    print(f"  [ok] Current transcript ingested")

    # ------------------------------------------------------------------
    # Step 2.5 — kg-ingest: previous quarter Earnings Call Transcript
    # ------------------------------------------------------------------
    print(f"\n[Step 2.5] kg-ingest — Transcript (prev quarter: {prev_fiscal_quarter} FY{prev_fiscal_year})")
    invoke_lambda(KG_INGEST_LAMBDA, {
        "s3_bucket":        "earning-call-transcripts",  # static
        "s3_key":           prev_transcript_s3_key,
        "form_type":        "Transcript",                # static
        "ticker":           ticker,
        "company_name":     company_name,
        "cik":              cik,
        "cusip6":           cusip6,
        "fiscal_year":      prev_fiscal_year,
        "fiscal_quarter":   prev_fiscal_quarter,
        "period_of_report": prev_period_of_report,
    })
    print(f"  [ok] Previous quarter transcript ingested")

    # ------------------------------------------------------------------
    # Step 3 — research-content (runs after all ingestions complete)
    # ------------------------------------------------------------------
    print(f"\n[Step 3] research-content")
    invoke_lambda(RESEARCH_LAMBDA, {
        "company": company_name,
        "year":    fiscal_year,
        "quarter": fiscal_quarter,
        "calls": [
            {"year": fiscal_year,      "quarter": fiscal_quarter},
            {"year": prev_fiscal_year,  "quarter": prev_fiscal_quarter},
        ],
    })
    print(f"  [ok] Research content generated")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("Fetching rows from DB...")
    df = get_data(DB_USER, QUERY)

    if df is None or df.empty:
        print("No rows returned. Exiting.")
        sys.exit(0)

    total = len(df)
    print(f"Found {total} row(s) to process.\n")

    PARALLEL = 50
    errors = []
    rows = df.to_dict(orient="records")
    total = len(rows)

    def _run(idx_row):
        idx, row = idx_row
        try:
            process_row(row, idx, total)
            return None
        except Exception as e:
            ticker = row.get("ticker", "?")
            print(f"  [ERROR] {ticker}: {e}")
            return {"ticker": ticker, "error": str(e)}

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        futures = {
            pool.submit(_run, (idx, row)): row
            for idx, row in enumerate(rows, start=1)
        }
        for future in as_completed(futures):
            result = future.result()
            if result:
                errors.append(result)

    print(f"\n{'='*70}")
    print(f"Pipeline complete. Processed {total} row(s), {len(errors)} error(s).")
    if errors:
        print("\nFailed rows:")
        for err in errors:
            print(f"  - {err['ticker']}: {err['error']}")

if __name__ == "__main__":
    main()

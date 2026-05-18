"""
AWS Lambda handler for generating earnings call analysis reports.

Wraps compare_calls.py to run as a Lambda function with Docker.
Takes company, year, quarter, mode via the event payload, generates
the analysis report (Markdown + DOCX), uploads DOCX to S3, and
returns the markdown content.

Environment variables (set in Lambda configuration):
    NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD, NEO4J_DATABASE,
    OPENAI_API_KEY, DEEPSEEK_API_KEY, S3_BUCKET

Invocation (boto3):
    lambda_client.invoke(
        FunctionName="earningcall-q",
        Payload=json.dumps({
            "company": "NVIDIA",
            "year": 2026,
            "quarter": "Q3",
            "mode": "all",
            "provider": "deepseek",
            "model": "deepseek-chat"
        })
    )
"""

import json
import os
import re
import sys
import time

import boto3

# compare_calls.py is copied into the same LAMBDA_TASK_ROOT
import compare_calls

S3_BUCKET = "research-content-data"
s3_client = boto3.client("s3")


def _filter_discovery(discovery, company, year, quarter):
    """
    Narrow discovery results to a specific year/quarter.
    Mirrors the --year / --quarter CLI logic from compare_calls.main().
    """
    target_fy = year
    target_fq = quarter  # may be None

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
        raise ValueError(
            f"No filing found for{fq_label} FY{target_fy}. Available: {avail}"
        )
    discovery["filings"] = filtered_filings

    # Find the targeted transcript for point4/point6
    with compare_calls.driver.session(database=compare_calls.NEO4J_DATABASE) as s:
        all_tx = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType = 'Transcript'
              AND any(n IN f.names WHERE toLower(n) CONTAINS toLower($name))
            RETURN f.formId AS formId, f.fiscalYear AS fy,
                   f.fiscalQuarter AS fq, f.periodOfReport AS period
            ORDER BY f.periodOfReport DESC
            """,
            name=company.strip(),
        ).data()

    target_tx = [
        t for t in all_tx
        if t["fy"] == target_fy
        and (target_fq is None or t["fq"] == target_fq)
    ]
    if target_tx:
        discovery["latest_tx_id"] = target_tx[0]["formId"]
        target_period = target_tx[0]["period"]
        prior = next(
            (t for t in all_tx if t["period"] < target_period), None
        )
        discovery["latest_prior_tx_id"] = prior["formId"] if prior else None
    else:
        fq_label = f" {target_fq}" if target_fq else ""
        raise ValueError(f"No transcript found for{fq_label} FY{target_fy}.")

    return discovery


def _resolve_transcript_id(company, year, quarter):
    """Look up a transcript formId by company + fiscal year + quarter."""
    with compare_calls.driver.session(database=compare_calls.NEO4J_DATABASE) as s:
        row = s.run(
            """
            MATCH (f:Form)
            WHERE f.formType = 'Transcript'
              AND f.fiscalYear = $fy
              AND f.fiscalQuarter = $fq
              AND any(n IN f.names WHERE toLower(n) CONTAINS toLower($name))
            RETURN f.formId AS formId
            ORDER BY f.periodOfReport DESC
            LIMIT 1
            """,
            name=company.strip(),
            fy=year,
            fq=quarter,
        ).single()
    if not row:
        raise ValueError(
            f"No transcript found for {company} {quarter} FY{year}"
        )
    return row["formId"]


def _run_analysis(company, year, quarter, mode, model, provider,
                  calls=None):
    """
    Core analysis logic extracted from compare_calls.main().
    Returns (combined_md, docx_sections, company_name, latest_fq, latest_fy).

    If `calls` is provided (list of 2 dicts with year/quarter), those specific
    transcripts are used for point4/point6 instead of auto-discovery.
    """
    discovery = compare_calls.find_filings(company)
    company_name = discovery["company_display"]

    if calls:
        # calls[0] = current quarter, calls[1] = prior quarter.
        # Don't filter filings — let point3 run on all discovered 10-Q filings
        # (matches local compare_calls.py behaviour).

        # First call = current, second call = prior
        discovery["latest_tx_id"] = _resolve_transcript_id(
            company, calls[0]["year"], calls[0]["quarter"]
        )
        if len(calls) >= 2:
            discovery["latest_prior_tx_id"] = _resolve_transcript_id(
                company, calls[1]["year"], calls[1]["quarter"]
            )
    elif year:
        discovery = _filter_discovery(discovery, company, year, quarter)

    modes = [mode] if mode != "all" else ["point3", "point4", "point6"]

    all_md_parts = []
    docx_sections = []
    latest_fq = latest_fy = None

    for m in modes:
        print(f"\n{'='*60}")
        print(f"  Running {m}")
        print(f"{'='*60}\n")

        if m == "point3":
            for fi_idx, f in enumerate(discovery["filings"]):
                is_older = fi_idx > 0
                print(
                    f"\n-- point3 for {f['filing_type']} "
                    f"{f['filing_fq']} FY{f['filing_fy']}"
                    f"{' (condensed)' if is_older else ''} --"
                )
                report_md, tenq, current_tx, prior_tx = compare_calls.generate_report(
                    f["filing_id"], f["current_tx_id"], f["prior_tx_id"],
                    model=model, provider=provider,
                    condensed=is_older,
                )
                fq = tenq["fiscalQuarter"]
                fy = tenq["fiscalYear"]
                latest_fq, latest_fy = fq, fy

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
                    subtitle = f"{fq} FY{fy} — {filing_label} vs. Earnings Call Analysis"
                    quarter_dates = f"Quarter ending {tenq['quarterEndHuman']}"

                all_md_parts.append(report_md)
                docx_sections.append({
                    "md_text": report_md,
                    "subtitle": subtitle,
                    "quarter_dates": quarter_dates,
                })

        elif m == "point4":
            current_tx_id = discovery["latest_tx_id"]
            prior_tx_id = discovery["latest_prior_tx_id"]
            if not prior_tx_id:
                print("Skipping point4: need at least two transcripts.")
                continue
            report_md, current_tx, prior_tx = compare_calls.generate_point4(
                current_tx_id, prior_tx_id, model=model, provider=provider
            )
            fq = current_tx["fiscalQuarter"]
            fy = current_tx["fiscalYear"]
            latest_fq, latest_fy = fq, fy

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

        elif m == "point6":
            current_tx_id = discovery["latest_tx_id"]
            report_md, current_tx = compare_calls.generate_point6(
                current_tx_id, model=model, provider=provider
            )
            fq = current_tx["fiscalQuarter"]
            fy = current_tx["fiscalYear"]
            latest_fq, latest_fy = fq, fy

            subtitle = f"{fq} FY{fy} — Call Insights"
            quarter_dates = f"Quarter ending {current_tx['quarterEndHuman']}"

            all_md_parts.append(report_md)
            docx_sections.append({
                "md_text": report_md,
                "subtitle": subtitle,
                "quarter_dates": quarter_dates,
            })

    # Deduplicate identical bullets/paragraphs across sections
    all_md_parts = compare_calls.dedup_across_sections(all_md_parts)
    # Keep docx_sections in sync with deduped markdown
    for i, sec in enumerate(docx_sections):
        sec["md_text"] = all_md_parts[i]

    combined_md = "\n\n---\n\n".join(all_md_parts)
    return combined_md, docx_sections, company_name, latest_fq, latest_fy


def lambda_handler(event, context):
    """
    Lambda entry point.

    Event fields:
        company      (required): Company name, e.g. "NVIDIA", "Apple"
        year         (optional): Fiscal year, e.g. 2026
        quarter      (optional): Fiscal quarter, e.g. "Q3". Requires year.
        mode         (optional): "point3", "point4", "point6", or "all" (default: "all")
        provider     (optional): "deepseek" or "openai" (default: "deepseek")
        model        (optional): Model name (default: provider's default)
        calls        (optional): List of 2 earnings calls to compare, e.g.
                     [{"year": 2026, "quarter": "Q3"}, {"year": 2026, "quarter": "Q1"}]
                     First entry = current call, second = prior call.
                     Used by point4 and point6 to override auto-discovery.
    """
    t0 = time.time()

    # Validate
    company = event.get("company")
    if not company:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": "Missing required field: company"}),
        }

    year = event.get("year")
    quarter = event.get("quarter")
    mode = event.get("mode", "all")
    provider = event.get("provider", "deepseek")
    model = event.get("model") or compare_calls.PROVIDERS[provider]["default_model"]
    calls = event.get("calls")

    if quarter and not year:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": "quarter requires year"}),
        }

    if calls:
        if not isinstance(calls, list) or len(calls) < 1 or len(calls) > 2:
            return {
                "statusCode": 400,
                "body": json.dumps({"error": "calls must be a list of 1 or 2 objects with year and quarter"}),
            }
        for i, c in enumerate(calls):
            if not isinstance(c, dict) or "year" not in c or "quarter" not in c:
                return {
                    "statusCode": 400,
                    "body": json.dumps({"error": f"calls[{i}] must have year and quarter"}),
                }

    valid_modes = ("point3", "point4", "point6", "all")
    if mode not in valid_modes:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": f"Invalid mode: {mode}. Must be one of {valid_modes}"}),
        }

    if provider not in compare_calls.PROVIDERS:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": f"Invalid provider: {provider}. Must be one of {list(compare_calls.PROVIDERS.keys())}"}),
        }

    print(f"Request: company={company} year={year} quarter={quarter} "
          f"mode={mode} provider={provider} model={model} calls={calls}")

    try:
        combined_md, docx_sections, company_name, latest_fq, latest_fy = (
            _run_analysis(company, year, quarter, mode, model, provider,
                          calls=calls)
        )
    except ValueError as e:
        return {
            "statusCode": 404,
            "body": json.dumps({"error": str(e)}),
        }
    except Exception as e:
        print(f"ERROR: {e}")
        return {
            "statusCode": 500,
            "body": json.dumps({"error": str(e)}),
        }

    # Build DOCX in /tmp
    safe_name = re.sub(r"[^a-zA-Z0-9]", "_", company_name).strip("_")
    tag = f"{latest_fq}FY{latest_fy}" if latest_fq and latest_fy else "Analysis"
    docx_filename = f"{safe_name}_{tag}_Full_Analysis.docx"
    docx_path = f"/tmp/{docx_filename}"

    compare_calls.md_to_docx(docx_sections, docx_path, company=company_name)

    # Upload DOCX to S3
    s3_key = None
    if S3_BUCKET:
        s3_key = f"reports/{docx_filename}"
        s3_client.upload_file(
            docx_path, S3_BUCKET, s3_key,
            ExtraArgs={"ContentType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
        )
        print(f"Uploaded s3://{S3_BUCKET}/{s3_key}")

    # Clean up
    os.remove(docx_path)

    elapsed = time.time() - t0
    print(f"Done in {elapsed:.1f}s")

    compare_calls.driver.close()

    result = {
        "company": company_name,
        "mode": mode,
        "year": year,
        "quarter": quarter,
        "provider": provider,
        "model": model,
        "markdown": combined_md,
        "docx_s3_key": s3_key,
        "elapsed_seconds": round(elapsed, 1),
        "word_count": len(combined_md.split()),
    }

    return {
        "statusCode": 200,
        "body": json.dumps(result),
    }

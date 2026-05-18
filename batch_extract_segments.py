"""
Batch extract segments for all companies in links.xlsx.
Saves JSON + Markdown to ~/Downloads/ with naming: COMPANYNAME_FORMTYPE_FYXXXX.json/.md
"""

import json
import os
import sys
import traceback

# Reuse everything from extract_segments
from extract_segments import (
    driver,
    NEO4J_DATABASE,
    find_segment_chunks,
    extract_breakdown,
    clean_zero_values,
    format_markdown,
)

OUTPUT_DIR = os.path.expanduser("~/Downloads")

# Only the 10 companies from links.xlsx — filtered to 10-K and 10-Q
# (formId, filename) pairs derived from the KG
JOBS = [
    # NVIDIA
    ("0001045810-26-000021", "NVIDIACORP_10-K_FY2026"),
    ("nvda-10q-2025-10-26",  "NVIDIACORP_10-Q_FY2026_Q3"),
    # ALPHABET
    ("0001652044-26-000018", "ALPHABETINC_10-K_FY2025"),
    ("goog-10q-2025-09-30",  "ALPHABETINC_10-Q_FY2025_Q3"),
    # META
    ("0001628280-26-003942", "METAPLATFORMSINC_10-K_FY2025"),
    ("meta-10q-2025-09-30",  "METAPLATFORMSINC_10-Q_FY2025_Q3"),
    # REDDIT
    ("0001713445-26-000022", "REDDITINC_10-K_FY2025"),
    ("rddt-10q-2025-09-30",  "REDDITINC_10-Q_FY2025_Q3"),
    # CROWDSTRIKE
    ("0001535527-26-000010", "CROWDSTRIKEHOLDINGSINC_10-K_FY2026"),
    ("crwd-10q-2025-10-31",  "CROWDSTRIKEHOLDINGSINC_10-Q_FY2026_Q3"),
    # PALANTIR
    ("0001321655-26-000011", "PALANTIRTECHNOLOGIESINC_10-K_FY2025"),
    ("pltr-10q-2025-09-30",  "PALANTIRTECHNOLOGIESINC_10-Q_FY2025_Q3"),
    # ELI LILLY
    ("0000059478-26-000013", "ELILILLYANDCO_10-K_FY2025"),
    ("lly-10q-2025-09-30",   "ELILILLYANDCO_10-Q_FY2025_Q3"),
    # AMAZON
    ("0001018724-26-000004", "AMAZONCOMINC_10-K_FY2025"),
    ("amzn-10q-2025-09-30",  "AMAZONCOMINC_10-Q_FY2025_Q3"),
    # AST SPACEMOBILE
    ("0001780312-26-000006", "ASTSPACEMOBILEINC_10-K_FY2025"),
    ("asts-10q-2025-09-30",  "ASTSPACEMOBILEINC_10-Q_FY2025_Q3"),
    # AXON
    ("0001628280-26-011360", "AXONENTERPRISEINC_10-K_FY2025"),
    ("axon-10q-2025-09-30",  "AXONENTERPRISEINC_10-Q_FY2025_Q3"),
]


def resolve_scope(form_id):
    """Look up filing metadata from the KG."""
    with driver.session(database=NEO4J_DATABASE) as session:
        row = session.run(
            """
            MATCH (f:Form {formId: $fid})
            OPTIONAL MATCH (c:Company)-[:FILED]->(f)
            RETURN f.formId AS formId, f.formType AS formType,
                   f.fiscalYear AS fiscalYear,
                   f.fiscalQuarter AS fiscalQuarter,
                   f.periodOfReport AS periodOfReport,
                   coalesce(c.names[0], f.names[0], 'Unknown') AS company
            """,
            fid=form_id,
        ).single()
    if not row:
        return None
    return dict(row)


def main():
    total = len(JOBS)
    succeeded = 0
    failed = []

    for i, (form_id, filename) in enumerate(JOBS, 1):
        print(f"\n{'#'*60}")
        print(f"  [{i}/{total}] {filename}")
        print(f"{'#'*60}")

        json_path = os.path.join(OUTPUT_DIR, f"{filename}.json")
        md_path = os.path.join(OUTPUT_DIR, f"{filename}.md")

        # Skip if already extracted
        if os.path.exists(json_path):
            print(f"  SKIP — {json_path} already exists")
            succeeded += 1
            continue

        scope = resolve_scope(form_id)
        if not scope:
            print(f"  ERROR: formId '{form_id}' not found in KG")
            failed.append(filename)
            continue

        form_type = scope.get("formType", "10-K")
        company = scope["company"]
        print(f"  Company: {company} | Type: {form_type}")

        try:
            print("  Searching for segment/revenue chunks...")
            chunks, unit_multiplier = find_segment_chunks(form_id, form_type)
            if not chunks:
                print("  ERROR: No segment-related chunks found")
                failed.append(filename)
                continue

            print(f"  Sending {len(chunks)} chunks to DeepSeek...")
            raw_json = extract_breakdown(chunks, scope, unit_multiplier=unit_multiplier)

            data = json.loads(raw_json)
            data = clean_zero_values(data)

            # Save JSON
            with open(json_path, "w") as f:
                json.dump(data, f, indent=2)
            print(f"  Saved {json_path}")

            # Save Markdown
            md_content = format_markdown(data)
            with open(md_path, "w") as f:
                f.write(md_content)
            print(f"  Saved {md_path}")

            seg = len(data.get("segment_revenue", []))
            geo = len(data.get("geographic_revenue", []))
            dis = len(data.get("disaggregated_revenue", []))
            print(f"  Results: {seg} segments, {geo} geographic, {dis} disaggregated")
            succeeded += 1

        except Exception as e:
            print(f"  ERROR: {e}")
            traceback.print_exc()
            failed.append(filename)

    print(f"\n{'='*60}")
    print(f"  DONE: {succeeded}/{total} succeeded, {len(failed)} failed")
    if failed:
        print(f"  Failed: {', '.join(failed)}")
    print(f"{'='*60}")

    driver.close()


if __name__ == "__main__":
    main()

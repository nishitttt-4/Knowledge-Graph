"""
Build 10-Q portion of the Neo4j knowledge graph WITHOUT touching existing 10-K data.

Preconditions:
- data/<company>/form10q/*.json must exist (produced by fetch_apple_10q.py).
- Existing KG with 10-K data is fine; all writes here are MERGE-based.

Pipeline:
  1. Backfill formType="10-K" on any legacy Form nodes (idempotent).
  2. Step 1 (chunks + embeddings) for 10-Q.
  3. Step 2 (Form/Section/SubSection + summaries + hierarchy edges) for 10-Q.
  4. Ensure a Company node per cusip6 and wire FILED edges to every Form
     (10-K and 10-Q alike) - so Apple sits on top of both.
  5. Verify counts.

Step 0 (reset) is intentionally NEVER invoked.
Step 3 (Form 13 holdings) is skipped because form13.csv is empty for 10-Q data.
"""

from build_kg import (
    step_1_mvg,
    step_2_expand_context,
    step_backfill_form_type,
    step_ensure_company,
    verify,
    gdb,
)


def main():
    print("\n### Starting Apple 10-K + 10-Q KG build (preserves existing graph) ###\n")
    # Tag pre-existing (e.g. NetApp) Form nodes as 10-K so formType is never NULL
    step_backfill_form_type(default_form_type="10-K")

    # Ingest Apple 10-K (from data/single/apple/form10k/*.json)
    step_1_mvg(form_type="10-K")
    step_2_expand_context(form_type="10-K")
    step_ensure_company(form_type="10-K")

    # Ingest Apple 10-Q (from data/single/apple/form10q/*.json)
    step_1_mvg(form_type="10-Q")
    step_2_expand_context(form_type="10-Q")
    step_ensure_company(form_type="10-Q")

    verify()


if __name__ == "__main__":
    try:
        main()
    finally:
        gdb.close()

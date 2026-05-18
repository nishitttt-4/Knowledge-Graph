"""
Ingest the Apple earnings-call transcript into the existing KG without
touching the 10-K or 10-Q subgraphs.

Preconditions:
- data/single/apple/transcript/*.json must exist (run parse_transcript.py).
- Existing graph with 10-K + 10-Q data is fine; all writes are MERGE-based.

Pipeline (same shape as build_10q.py):
  1. step_1_mvg("Transcript")          -> Chunks + embeddings
  2. step_2_expand_context("Transcript") -> Form + Section + SubSection + summaries + hierarchy edges
  3. step_ensure_company("Transcript")   -> (:Company {APPLE})-[:FILED]->(:Form)
  4. verify()
"""

from build_kg import (
    step_1_mvg,
    step_2_expand_context,
    step_ensure_company,
    verify,
    gdb,
)


def main():
    print("\n### Ingesting Apple Q1 FY2026 earnings-call transcript ###\n")
    step_1_mvg(form_type="Transcript")
    step_2_expand_context(form_type="Transcript")
    step_ensure_company(form_type="Transcript")
    verify()


if __name__ == "__main__":
    try:
        main()
    finally:
        gdb.close()

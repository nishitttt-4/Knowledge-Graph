"""
Incrementally ingest a single 10-K filing into the existing Knowledge Graph.

Usage:
    python ingest_10k.py data/single/fhld/form10k/000147793226002310.json
"""

import sys
import os

# Reuse everything from build_kg
from build_kg import (
    gdb,
    step_1_mvg,
    step_2_expand_context,
    step_3_add_structured_data,
    step_ensure_company,
    verify,
)


def main():
    if len(sys.argv) < 2:
        print("Usage: python ingest_10k.py <path-to-json>")
        sys.exit(1)

    json_path = sys.argv[1]
    if not os.path.exists(json_path):
        print(f"File not found: {json_path}")
        sys.exit(1)

    print(f"Ingesting {json_path} into the Knowledge Graph (incremental, no reset)...\n")

    # Steps 1 and 2 use MERGE so they are idempotent — existing data is untouched
    step_1_mvg(form_type="10-K")
    step_2_expand_context(form_type="10-K")
    step_3_add_structured_data()
    step_ensure_company(form_type="10-K")
    verify()
    gdb.close()
    print("\nDone!")


if __name__ == "__main__":
    main()

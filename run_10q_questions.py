"""
Batch-run the 20 10-Q analyst questions against the Apple 10-Q filing
using query_kg.ask() and write a Markdown report.
"""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from query_kg import list_filings, ask, driver

QUESTIONS = [
    "Are accounting practices conservative, moderate, or aggressive?",
    "What accounting estimate/policy/standard changes were implemented?",
    "What contingent liabilities and off-balance sheet risks exist?",
    "How is working capital trending?",
    "Which segments/geographies drive growth vs. lag?",
    "Is growth organic or acquisition-driven?",
    "What is revenue quality and sustainability?",
    "Are there pricing pressures or volume concerns?",
    "What drives gross/operating margin expansion or contraction?",
    "How is operating leverage trending?",
    "What non-recurring items affect results?",
    "Is the company generating genuine cash?",
    "What is the capital allocation strategy?",
    "Is the balance sheet strengthening or weakening?",
    "What are the most material risks and have they changed?",
    "What do commitments reveal about future cash needs?",
    "What guidance and strategic priorities did management provide?",
    "How is each segment performing vs. its own history?",
    "How does the company compare competitively?",
    "What hidden insights exist in footnotes?",
]

TARGET_FORM_ID = "apple-10q-2025-12-27"
OUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "10q_answers.md")


def main():
    filings = list_filings()
    scope = next((f for f in filings if f["formId"] == TARGET_FORM_ID), None)
    if scope is None:
        print(f"Filing {TARGET_FORM_ID} not in graph.")
        sys.exit(1)

    header = (
        f"# Apple 10-Q Analyst Q&A\n\n"
        f"**Filing:** {scope['company']} {scope['formType']} "
        f"{scope['fiscalQuarter']} FY{scope['fiscalYear']} "
        f"(period {scope['periodOfReport']})\n\n"
        f"**formId:** `{scope['formId']}`\n\n---\n\n"
    )

    with open(OUT_PATH, "w") as fh:
        fh.write(header)
        for i, q in enumerate(QUESTIONS, 1):
            print(f"[{i}/{len(QUESTIONS)}] {q}")
            answer = ask(q, scope)
            fh.write(f"## Q{i}. {q}\n\n{answer}\n\n---\n\n")
            fh.flush()

    driver.close()
    print(f"\nWrote {OUT_PATH}")


if __name__ == "__main__":
    main()

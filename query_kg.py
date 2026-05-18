"""
Interactive RAG query tool for the SEC Knowledge Graph.

At startup you MUST pick exactly one filing to query. All retrieval is then
strictly scoped to that formId — no cross-filing bleed.

Usage:
    python3 query_kg.py
"""

import os
import sys
from dotenv import load_dotenv
from neo4j import GraphDatabase
from openai import OpenAI
from qdrant_client import QdrantClient

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
client = OpenAI(api_key=OPENAI_API_KEY)
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)


def list_filings():
    """Return every Form in the graph with metadata for the startup picker."""
    with driver.session(database=NEO4J_DATABASE) as session:
        rows = session.run(
            """
            MATCH (f:Form)
            OPTIONAL MATCH (c:Company)-[:FILED]->(f)
            WITH f, coalesce(c.names[0], f.names[0], 'Unknown') AS company
            OPTIONAL MATCH (f)-[:HAS_SECTION]->(:Section)-[:HAS_SUBSECTION]->(:SubSection)-[:HAS_CHUNK]->(ch:Chunk)
            WITH f, company, count(ch) AS chunkCount
            RETURN f.formId AS formId,
                   f.formType AS formType,
                   f.fiscalYear AS fiscalYear,
                   f.fiscalQuarter AS fiscalQuarter,
                   f.periodOfReport AS periodOfReport,
                   company,
                   chunkCount
            ORDER BY company, f.formType, f.fiscalYear, f.fiscalQuarter
            """
        )
        return [dict(r) for r in rows]


def pick_filing(filings):
    """Force the user to pick exactly one Form. No default, no 'all'."""
    if not filings:
        print("No Form nodes in the graph. Run build_kg.py / build_10q.py first.")
        sys.exit(1)

    print("\nAvailable filings in the Knowledge Graph:\n")
    for i, f in enumerate(filings, 1):
        fy = f["fiscalYear"] or "?"
        fq = f["fiscalQuarter"] or ""
        period = f"  period {f['periodOfReport']}" if f["periodOfReport"] else ""
        chunks = f["chunkCount"]
        print(
            f"  [{i}] {f['company']:<18} {f['formType']:<5} "
            f"FY{fy}{(' ' + fq) if fq else ''}{period}  "
            f"({chunks} chunks)  formId={f['formId']}"
        )

    while True:
        try:
            raw = input(f"\nPick a filing [1-{len(filings)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(0)
        if raw.isdigit() and 1 <= int(raw) <= len(filings):
            chosen = filings[int(raw) - 1]
            print(
                f"\nScoped to: {chosen['company']} {chosen['formType']} "
                f"{chosen['fiscalQuarter'] or ''} (formId={chosen['formId']})\n"
            )
            return chosen
        print(f"  Invalid choice. Enter 1-{len(filings)}.")


def ask(question, scope):
    """Answer `question` using ONLY chunks whose formId == scope['formId']."""
    embedding = client.embeddings.create(
        input=question, model="text-embedding-ada-002"
    ).data[0].embedding

    # Vector search via Qdrant, scoped to the chosen filing
    hits = qdrant.query_points(
        collection_name="chunks",
        query=embedding,
        query_filter={
            "must": [{"key": "formId", "match": {"value": scope["formId"]}}]
        },
        limit=30,
    ).points
    chunk_ids = [h.payload["chunkId"] for h in hits]

    with driver.session(database=NEO4J_DATABASE) as session:
        if chunk_ids:
            filing_results = session.run(
                """
                MATCH (f:Form {formId: $formId})-[:HAS_SECTION]->(s:Section)
                      -[:HAS_SUBSECTION]->(ss:SubSection)-[:HAS_CHUNK]->(node:Chunk)
                WHERE node.chunkId IN $chunkIds
                RETURN node.text AS text,
                       f.names[0] AS company,
                       f.formType AS formType,
                       f.fiscalQuarter AS fq,
                       s.item AS item,
                       ss.slug AS subslug
                """,
                formId=scope["formId"],
                chunkIds=chunk_ids,
            )
            chunks = [
                f"[{r['company']} {r['formType']}{' ' + r['fq'] if r['fq'] else ''} — {r['item']} / {r['subslug']}]\n{r['text']}"
                for r in filing_results
            ]
        else:
            chunks = []

    if not chunks:
        return (
            f"No matching chunks found in {scope['company']} {scope['formType']} "
            f"(formId={scope['formId']}). Try a more specific question."
        )

    context = "\n\n---\n\n".join(chunks)

    scope_label = (
        f"{scope['company']} {scope['formType']}"
        f"{(' ' + scope['fiscalQuarter']) if scope['fiscalQuarter'] else ''}"
        f"{(' FY' + str(scope['fiscalYear'])) if scope['fiscalYear'] else ''}"
        f"{(' period ' + scope['periodOfReport']) if scope['periodOfReport'] else ''}"
    )

    if scope["formType"] == "Transcript":
        system_prompt = (
            f"You are a senior financial analyst writing for an investment committee. "
            f"You are analyzing EXACTLY ONE earnings-call transcript: {scope_label}. "
            f"Every context chunk is from that call only — do NOT reference any other "
            f"filing or call.\n\n"
            f"RULES:\n"
            f"1. Commit to a direct answer. Hedging like 'the transcript doesn't say' is "
            f"FORBIDDEN unless the context is literally empty.\n"
            f"2. Attribute every substantive claim to the speaker who said it. The chunks "
            f"use inline 'Speaker: ...' markers — use them to say 'Cook said X', "
            f"'Parekh said Y'. Distinguish prepared remarks from Q&A when it matters.\n"
            f"3. For judgment questions (is guidance bullish, is management deflecting, "
            f"are they hedging on margins), pick a side and defend it with 2-3 direct "
            f"quotes or specific figures from the call.\n"
            f"4. Cite using the section/sub-section slug shown in the chunk header "
            f"(e.g. 'prepared_remarks / ceo-remarks-timothy-cook', "
            f"'qa / qa4-benjamin-reitzes'). Do NOT invent SEC item codes like "
            f"'part1_item2' — this is a call transcript, not a 10-K/10-Q.\n"
            f"5. Only refuse to answer if the context is empty or unrelated."
        )
    else:
        system_prompt = (
            f"You are a senior financial analyst writing for an investment committee. "
            f"You are analyzing EXACTLY ONE filing: {scope_label}. Every context chunk "
            f"below is from that filing only — do NOT reference any other filing, fiscal "
            f"year, or quarter.\n\n"
            f"RULES:\n"
            f"1. You MUST commit to a direct answer. The user is a professional who "
            f"understands judgment calls. Hedging phrases like 'it's not possible to "
            f"definitively say', 'the filing doesn't explicitly classify', or 'without "
            f"more information' are FORBIDDEN. Every question has an answer inferable "
            f"from the context — infer it.\n"
            f"2. For qualitative/judgment questions (conservative vs aggressive, "
            f"organic vs acquisition-driven, trending up vs down, sustainable vs not), "
            f"pick one option and defend it with at least 2-3 specific data points from "
            f"the context (dollar amounts, percentages, section citations).\n"
            f"3. Signals to look for when judging accounting conservatism: revenue "
            f"recognition timing, deferred revenue movements, reserve/allowance levels, "
            f"tax positions (especially uncertain tax positions), lease treatments, "
            f"share-based compensation, gap between net income and operating cash flow, "
            f"capitalization vs expensing choices, contingency disclosures.\n"
            f"4. Cite the section item (e.g. 'part1_item2', 'part1_item1') after each "
            f"figure or claim so the reader can verify.\n"
            f"5. Only refuse to answer if the context is literally empty or completely "
            f"unrelated to the question."
        )

    response = client.chat.completions.create(
        model="gpt-4o",
        temperature=0.2,
        messages=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Context:\n{context}\n\nQuestion: {question}",
            },
        ],
    )
    return response.choices[0].message.content


def main():
    print("SEC Knowledge Graph Query Tool")
    filings = list_filings()
    scope = pick_filing(filings)

    print("Ask questions against the selected filing. Type 'quit' to exit.")
    print("Type 'switch' to pick a different filing.\n")

    while True:
        try:
            question = input("Question: ").strip()
        except (EOFError, KeyboardInterrupt):
            break

        if not question:
            continue
        if question.lower() in ("quit", "exit", "q"):
            break
        if question.lower() == "switch":
            scope = pick_filing(filings)
            continue

        print()
        print(ask(question, scope))
        print()

    driver.close()
    print("Goodbye!")


if __name__ == "__main__":
    main()

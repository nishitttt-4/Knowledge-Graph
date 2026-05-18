"""
Transfer Knowledge Graph data from a local Neo4j instance to a remote one.

Copies all nodes (Company, Form, Section, SubSection, Chunk, Manager),
relationships, and constraints. Embeddings are stored in Qdrant (not Neo4j),
so this script only transfers the graph structure.

Usage:
    .venv/bin/python transfer_to_remote.py
    .venv/bin/python transfer_to_remote.py --remote-uri bolt://host:7687 --remote-pass pw
"""

import argparse
import os
import sys
import time

from dotenv import load_dotenv
from neo4j import GraphDatabase

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

# ── Local connection ──
LOCAL_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
LOCAL_USER = os.getenv("NEO4J_USERNAME", "neo4j")
LOCAL_PASS = os.getenv("NEO4J_PASSWORD")
LOCAL_DB = os.getenv("NEO4J_DATABASE") or "neo4j"

BATCH_SIZE = 500


def run_query(driver, db, query, **kwargs):
    with driver.session(database=db) as s:
        return [dict(r) for r in s.run(query, **kwargs)]


def run_write(driver, db, query, **kwargs):
    with driver.session(database=db) as s:
        return s.run(query, **kwargs).consume()


REL_DEFS = [
    ("FILED", "Company", "cusip6", "Form", "formId",
     "MATCH (c:Company)-[r:FILED]->(f:Form) RETURN c.cusip6 AS startKey, f.formId AS endKey, properties(r) AS props"),
    ("HAS_SECTION", "Form", "formId", "Section", "sectionId",
     "MATCH (f:Form)-[r:HAS_SECTION]->(s:Section) RETURN f.formId AS startKey, s.sectionId AS endKey, properties(r) AS props"),
    ("HAS_SUBSECTION", "Section", "sectionId", "SubSection", "subSectionId",
     "MATCH (s:Section)-[r:HAS_SUBSECTION]->(ss:SubSection) RETURN s.sectionId AS startKey, ss.subSectionId AS endKey, properties(r) AS props"),
    ("HAS_CHUNK", "SubSection", "subSectionId", "Chunk", "chunkId",
     "MATCH (ss:SubSection)-[r:HAS_CHUNK]->(c:Chunk) RETURN ss.subSectionId AS startKey, c.chunkId AS endKey, properties(r) AS props"),
    ("FIRST_CHUNK", "SubSection", "subSectionId", "Chunk", "chunkId",
     "MATCH (ss:SubSection)-[r:FIRST_CHUNK]->(c:Chunk) RETURN ss.subSectionId AS startKey, c.chunkId AS endKey, properties(r) AS props"),
    ("PART_OF", "Chunk", "chunkId", "Form", "formId",
     "MATCH (c:Chunk)-[r:PART_OF]->(f:Form) RETURN c.chunkId AS startKey, f.formId AS endKey, properties(r) AS props"),
    ("NEXT", "Chunk", "chunkId", "Chunk", "chunkId",
     "MATCH (c1:Chunk)-[r:NEXT]->(c2:Chunk) RETURN c1.chunkId AS startKey, c2.chunkId AS endKey, properties(r) AS props"),
    ("NEXT_FILING", "Form", "formId", "Form", "formId",
     "MATCH (f1:Form)-[r:NEXT_FILING]->(f2:Form) RETURN f1.formId AS startKey, f2.formId AS endKey, properties(r) AS props"),
    ("OWNS_STOCK_IN", "Manager", "cik", "Company", "cusip6",
     "MATCH (m:Manager)-[r:OWNS_STOCK_IN]->(c:Company) RETURN m.cik AS startKey, c.cusip6 AS endKey, properties(r) AS props"),
    ("INCORPORATED_IN", "Company", "cusip6", "Country", "code",
     "MATCH (c:Company)-[r:INCORPORATED_IN]->(co:Country) RETURN c.cusip6 AS startKey, co.code AS endKey, properties(r) AS props"),
]


def main():
    parser = argparse.ArgumentParser(description="Transfer Neo4j KG (graph only, no embeddings)")
    parser.add_argument("--remote-uri", default=os.getenv("REMOTE_NEO4J_URI", "bolt://localhost:7687"), help="Remote Neo4j bolt URI")
    parser.add_argument("--remote-user", default=os.getenv("REMOTE_NEO4J_USERNAME", "neo4j"))
    parser.add_argument("--remote-pass", default=os.getenv("REMOTE_NEO4J_PASSWORD", ""))
    parser.add_argument("--remote-db", default=os.getenv("REMOTE_NEO4J_DATABASE", "neo4j"))
    args = parser.parse_args()

    local_driver = GraphDatabase.driver(LOCAL_URI, auth=(LOCAL_USER, LOCAL_PASS))
    remote_driver = GraphDatabase.driver(args.remote_uri, auth=(args.remote_user, args.remote_pass))

    print("=" * 50)
    print("  Neo4j Knowledge Graph Transfer (graph only)")
    print(f"  Local:  {LOCAL_URI}")
    print(f"  Remote: {args.remote_uri}")
    print("  Note: embeddings are in Qdrant, not transferred here")
    print("=" * 50)

    # Test connections
    try:
        run_query(local_driver, LOCAL_DB, "RETURN 1")
        print("\n  Local connection:  OK")
    except Exception as e:
        print(f"\n  ERROR: Cannot connect to local Neo4j: {e}")
        sys.exit(1)

    try:
        run_write(remote_driver, args.remote_db, "RETURN 1")
        print("  Remote connection: OK")
    except Exception as e:
        print(f"\n  ERROR: Cannot connect to remote Neo4j: {e}")
        sys.exit(1)

    t0 = time.time()

    # Step 1: Constraints
    print("\n[1/4] Creating constraints on remote...")
    constraints = [
        "CREATE CONSTRAINT IF NOT EXISTS FOR (c:Company) REQUIRE c.cusip6 IS UNIQUE",
        "CREATE CONSTRAINT IF NOT EXISTS FOR (f:Form) REQUIRE f.formId IS UNIQUE",
        "CREATE CONSTRAINT IF NOT EXISTS FOR (s:Section) REQUIRE s.sectionId IS UNIQUE",
        "CREATE CONSTRAINT IF NOT EXISTS FOR (ss:SubSection) REQUIRE ss.subSectionId IS UNIQUE",
        "CREATE CONSTRAINT IF NOT EXISTS FOR (ch:Chunk) REQUIRE ch.chunkId IS UNIQUE",
        "CREATE CONSTRAINT IF NOT EXISTS FOR (m:Manager) REQUIRE m.cik IS UNIQUE",
    ]
    for c in constraints:
        run_write(remote_driver, args.remote_db, c)

    # Step 2: Transfer nodes (excluding embedding properties)
    print("\n[2/4] Transferring nodes...")
    # Properties to exclude (embeddings now in Qdrant)
    EXCLUDE_PROPS = {"textEmbedding", "summaryEmbedding"}

    node_defs = [
        ("Company", "cusip6"), ("Form", "formId"), ("Section", "sectionId"),
        ("SubSection", "subSectionId"), ("Chunk", "chunkId"),
        ("Manager", "cik"), ("Country", "code"),
    ]
    for label, id_prop in node_defs:
        count = run_query(local_driver, LOCAL_DB, f"MATCH (n:{label}) RETURN count(n) AS cnt")[0]["cnt"]
        print(f"\n  {label}: {count} nodes")
        if count == 0:
            continue

        transferred = 0
        skip = 0
        while skip < count:
            rows = run_query(
                local_driver, LOCAL_DB,
                f"MATCH (n:{label}) RETURN properties(n) AS props ORDER BY n.{id_prop} SKIP $skip LIMIT $limit",
                skip=skip, limit=BATCH_SIZE,
            )
            if not rows:
                break
            # Strip embedding properties
            props_list = []
            for r in rows:
                p = {k: v for k, v in r["props"].items() if k not in EXCLUDE_PROPS}
                props_list.append(p)

            run_write(
                remote_driver, args.remote_db,
                f"UNWIND $batch AS props MERGE (n:{label} {{{id_prop}: props.{id_prop}}}) SET n = props",
                batch=props_list,
            )
            transferred += len(props_list)
            skip += BATCH_SIZE
            print(f"    {transferred}/{count}", end="\r")
        print(f"    {transferred}/{count} done")

    # Step 3: Transfer relationships
    print("\n[3/4] Transferring relationships...")
    for rel_type, s_label, s_key, e_label, e_key, query in REL_DEFS:
        rows = run_query(local_driver, LOCAL_DB, query)
        total = len(rows)
        print(f"\n  :{rel_type} — {total} relationships")
        if total == 0:
            continue
        for i in range(0, total, BATCH_SIZE):
            batch = rows[i : i + BATCH_SIZE]
            run_write(
                remote_driver, args.remote_db,
                f"UNWIND $batch AS row "
                f"MATCH (a:{s_label} {{{s_key}: row.startKey}}) "
                f"MATCH (b:{e_label} {{{e_key}: row.endKey}}) "
                f"MERGE (a)-[r:{rel_type}]->(b) SET r += row.props",
                batch=batch,
            )
            done = min(i + BATCH_SIZE, total)
            print(f"    {done}/{total}", end="\r")
        print(f"    {total}/{total} done")

    # Step 4: Verify
    print("\n[4/4] Verifying transfer...")
    for label, id_prop in node_defs:
        local_cnt = run_query(local_driver, LOCAL_DB, f"MATCH (n:{label}) RETURN count(n) AS cnt")[0]["cnt"]
        remote_cnt = run_query(remote_driver, args.remote_db, f"MATCH (n:{label}) RETURN count(n) AS cnt")[0]["cnt"]
        status = "OK" if local_cnt == remote_cnt else "MISMATCH"
        print(f"  {label:<12} local={local_cnt:<6} remote={remote_cnt:<6} [{status}]")

    local_rels = run_query(local_driver, LOCAL_DB, "MATCH ()-[r]->() RETURN count(r) AS cnt")[0]["cnt"]
    remote_rels = run_query(remote_driver, args.remote_db, "MATCH ()-[r]->() RETURN count(r) AS cnt")[0]["cnt"]
    status = "OK" if local_rels == remote_rels else "MISMATCH"
    print(f"  {'Rels':<12} local={local_rels:<6} remote={remote_rels:<6} [{status}]")

    elapsed = time.time() - t0
    print(f"\nTransfer complete in {elapsed:.1f}s")

    local_driver.close()
    remote_driver.close()


if __name__ == "__main__":
    main()

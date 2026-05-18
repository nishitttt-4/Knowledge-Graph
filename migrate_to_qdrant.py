"""
Migrate all embeddings from Neo4j to Qdrant, then remove them from Neo4j.

Creates 4 Qdrant collections:
  - chunks          (from Chunk.textEmbedding)
  - forms           (from Form.summaryEmbedding)
  - sections        (from Section.summaryEmbedding)
  - subsections     (from SubSection.summaryEmbedding)

Usage:
    .venv/bin/python migrate_to_qdrant.py
    .venv/bin/python migrate_to_qdrant.py --skip-cleanup   # keep embeddings in Neo4j
"""

import argparse
import os
import sys
import time

from dotenv import load_dotenv
from neo4j import GraphDatabase
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"

QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

VECTOR_DIM = 1536
BATCH_SIZE = 20

neo4j_driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY, timeout=120)

# Collection definitions: (collection_name, node_label, id_property, embedding_property, metadata_fields)
COLLECTIONS = [
    ("chunks", "Chunk", "chunkId", "textEmbedding", ["formId", "item", "subSectionSlug", "chunkSeqId"]),
    ("forms", "Form", "formId", "summaryEmbedding", ["formType", "fiscalYear", "fiscalQuarter", "cik", "cusip6"]),
    ("sections", "Section", "sectionId", "summaryEmbedding", ["formId", "item", "title"]),
    ("subsections", "SubSection", "subSectionId", "summaryEmbedding", ["formId", "item", "title", "slug"]),
]


def run_neo4j(query, **kwargs):
    with neo4j_driver.session(database=NEO4J_DATABASE) as s:
        return [dict(r) for r in s.run(query, **kwargs)]


def create_collections():
    print("\n[1/4] Creating Qdrant collections...")
    for coll_name, *_ in COLLECTIONS:
        if qdrant.collection_exists(coll_name):
            print(f"  {coll_name}: already exists, recreating...")
            qdrant.delete_collection(coll_name)
        qdrant.create_collection(
            collection_name=coll_name,
            vectors_config=VectorParams(size=VECTOR_DIM, distance=Distance.COSINE),
        )
        print(f"  {coll_name}: created (dim={VECTOR_DIM}, cosine)")


def migrate_collection(coll_name, label, id_prop, emb_prop, meta_fields):
    print(f"\n  Migrating {label} -> {coll_name}...")

    # Count nodes with embeddings
    count = run_neo4j(
        f"MATCH (n:{label}) WHERE n.{emb_prop} IS NOT NULL RETURN count(n) AS c"
    )[0]["c"]
    print(f"    {count} nodes with embeddings")
    if count == 0:
        return 0

    # Fetch and upload in batches
    meta_return = ", ".join(f"n.{f} AS {f}" for f in meta_fields)
    query = (
        f"MATCH (n:{label}) WHERE n.{emb_prop} IS NOT NULL "
        f"RETURN n.{id_prop} AS id, n.{emb_prop} AS embedding, {meta_return} "
        f"ORDER BY n.{id_prop} SKIP $skip LIMIT $limit"
    )

    uploaded = 0
    skip = 0
    while skip < count:
        rows = run_neo4j(query, skip=skip, limit=BATCH_SIZE)
        if not rows:
            break

        points = []
        for i, row in enumerate(rows):
            payload = {id_prop: row["id"]}
            for f in meta_fields:
                val = row.get(f)
                if val is not None:
                    payload[f] = val
            points.append(PointStruct(
                id=skip + i,
                vector=row["embedding"],
                payload=payload,
            ))

        qdrant.upsert(collection_name=coll_name, points=points)
        uploaded += len(points)
        skip += BATCH_SIZE
        print(f"    {uploaded}/{count}", end="\r")

    print(f"    {uploaded}/{count} done")
    return uploaded


def migrate_all():
    print("\n[2/4] Migrating embeddings to Qdrant...")
    total = 0
    for coll_name, label, id_prop, emb_prop, meta_fields in COLLECTIONS:
        total += migrate_collection(coll_name, label, id_prop, emb_prop, meta_fields)
    print(f"\n  Total points uploaded: {total}")


def cleanup_neo4j():
    print("\n[3/4] Removing embeddings from Neo4j...")
    for coll_name, label, id_prop, emb_prop, meta_fields in COLLECTIONS:
        result = run_neo4j(
            f"MATCH (n:{label}) WHERE n.{emb_prop} IS NOT NULL "
            f"REMOVE n.{emb_prop} RETURN count(n) AS c"
        )
        print(f"  {label}.{emb_prop}: removed from {result[0]['c']} nodes")

    # Drop vector indexes that are no longer needed
    print("\n  Dropping Neo4j vector indexes...")
    indexes_to_drop = [
        "form_10k_chunks", "form_10k_forms",
        "form_10k_sections", "form_10k_subsections",
    ]
    for idx_name in indexes_to_drop:
        try:
            run_neo4j(f"DROP INDEX `{idx_name}` IF EXISTS")
            print(f"    Dropped: {idx_name}")
        except Exception as e:
            print(f"    WARN: {idx_name} — {e}")


def verify():
    print("\n[4/4] Verifying...")
    for coll_name, label, id_prop, emb_prop, meta_fields in COLLECTIONS:
        info = qdrant.get_collection(coll_name)
        neo4j_count = run_neo4j(f"MATCH (n:{label}) RETURN count(n) AS c")[0]["c"]
        qdrant_count = info.points_count
        print(f"  {coll_name:<14} Qdrant={qdrant_count:<6} Neo4j nodes={neo4j_count}")


def main():
    parser = argparse.ArgumentParser(description="Migrate embeddings from Neo4j to Qdrant")
    parser.add_argument("--skip-cleanup", action="store_true",
                        help="Keep embeddings in Neo4j (don't remove after migration)")
    args = parser.parse_args()

    print("=" * 50)
    print("  Neo4j -> Qdrant Embedding Migration")
    print(f"  Neo4j:  {NEO4J_URI}")
    print(f"  Qdrant: {QDRANT_URL}")
    print("=" * 50)

    # Test connections
    try:
        run_neo4j("RETURN 1")
        print("\n  Neo4j connection:  OK")
    except Exception as e:
        print(f"\n  ERROR: Cannot connect to Neo4j: {e}")
        sys.exit(1)

    try:
        qdrant.get_collections()
        print("  Qdrant connection: OK")
    except Exception as e:
        print(f"\n  ERROR: Cannot connect to Qdrant: {e}")
        sys.exit(1)

    t0 = time.time()

    create_collections()
    migrate_all()

    if not args.skip_cleanup:
        cleanup_neo4j()
    else:
        print("\n[3/4] Skipping Neo4j cleanup (--skip-cleanup)")

    verify()

    elapsed = time.time() - t0
    print(f"\nMigration complete in {elapsed:.1f}s")

    neo4j_driver.close()


if __name__ == "__main__":
    main()

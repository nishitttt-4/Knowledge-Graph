"""
Ingest news articles from CSV into the SEC GraphRAG.

Usage:
    source .venv/bin/activate
    python ingest_articles.py --csv apple.csv --cusip6 037833
"""

import argparse
import csv
import os

from dotenv import load_dotenv
from neo4j import GraphDatabase
from langchain_openai import OpenAIEmbeddings
from langchain.text_splitter import RecursiveCharacterTextSplitter
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE") or "neo4j"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")

embeddings_api = OpenAIEmbeddings(api_key=OPENAI_API_KEY)
qdrant = QdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)

_driver = GraphDatabase.driver(uri=NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))


class _DbProxy:
    def execute_query(self, query, *, database_=None, **kwargs):
        return _driver.execute_query(query, database_=database_ or NEO4J_DATABASE, **kwargs)
    def close(self):
        _driver.close()


gdb = _DbProxy()


def main():
    parser = argparse.ArgumentParser(description="Ingest news articles into the GraphRAG")
    parser.add_argument("--csv", required=True, help="Path to the articles CSV file")
    parser.add_argument("--cusip6", required=True, help="6-digit CUSIP of the company (e.g. 037833 for Apple)")
    args = parser.parse_args()

    csv_path = os.path.join(ROOT_DIR, args.csv) if not os.path.isabs(args.csv) else args.csv

    print(f"Connecting to Neo4j at {NEO4J_URI}")
    print(f"Database: {NEO4J_DATABASE}")
    print(f"Reading articles from {csv_path}")

    # Read CSV
    with open(csv_path, mode="r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
    print(f"Loaded {len(rows)} rows from CSV")

    # Create constraints
    gdb.execute_query(
        "CREATE CONSTRAINT unique_article IF NOT EXISTS FOR (a:Article) REQUIRE a.articleId IS UNIQUE"
    )
    gdb.execute_query(
        "CREATE CONSTRAINT unique_article_chunk IF NOT EXISTS FOR (ac:ArticleChunk) REQUIRE ac.chunkId IS UNIQUE"
    )

    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=2000, chunk_overlap=200, length_function=len, is_separator_regex=False,
    )

    # Ingest articles and chunks
    article_count = 0
    total_chunks = 0

    for i, row in enumerate(rows):
        body = (row.get("rewrite_body") or "").strip()
        if not body:
            continue

        newsid = row.get("newsid", str(i))
        title = (row.get("rewrite_headline") or row.get("title") or "").strip()
        source = (row.get("source") or "").strip()
        date = (row.get("newsdate") or "").strip()
        link = (row.get("link") or "").strip()

        # Create Article node
        gdb.execute_query(
            """
            MERGE (a:Article {articleId: $articleId})
                ON CREATE SET
                    a.title = $title,
                    a.source = $source,
                    a.date = $date,
                    a.link = $link
            """,
            articleId=newsid,
            title=title,
            source=source,
            date=date,
            link=link,
        )
        article_count += 1

        # Chunk the article body
        chunks = text_splitter.split_text(body)
        for seq, chunk_text in enumerate(chunks):
            chunk_id = f"article-{newsid}-chunk{seq:04d}"
            gdb.execute_query(
                """
                MERGE (ac:ArticleChunk {chunkId: $chunkId})
                    ON CREATE SET
                        ac.articleId = $articleId,
                        ac.text = $text,
                        ac.chunkSeqId = $seqId
                WITH ac
                MATCH (a:Article {articleId: $articleId})
                MERGE (a)-[:HAS_ARTICLE_CHUNK]->(ac)
                """,
                chunkId=chunk_id,
                articleId=newsid,
                text=chunk_text,
                seqId=seq,
            )
            total_chunks += 1

        if (i + 1) % 50 == 0:
            print(f"  Processed {i + 1}/{len(rows)} rows ({article_count} articles, {total_chunks} chunks)")

    print(f"\nCreated {article_count} Article nodes and {total_chunks} ArticleChunk nodes")

    # Link Company -> Article
    print(f"\nLinking articles to Company (cusip6={args.cusip6})...")
    result = gdb.execute_query(
        """
        MATCH (c:Company {cusip6: $cusip6}), (a:Article)
        WHERE NOT (c)-[:HAS_ARTICLE]->(a)
        MERGE (c)-[:HAS_ARTICLE]->(a)
        RETURN count(a) AS linked
        """,
        cusip6=args.cusip6,
    ).records
    print(f"  Linked {result[0]['linked']} articles to Company")

    # Create Qdrant collection for article chunks
    print("\nCreating Qdrant collection 'article_chunks'...")
    text_embedding = embeddings_api.embed_query("test")
    vector_dimensions = len(text_embedding)

    if not qdrant.collection_exists("article_chunks"):
        qdrant.create_collection(
            collection_name="article_chunks",
            vectors_config=VectorParams(size=vector_dimensions, distance=Distance.COSINE),
        )

    # Generate embeddings and store in Qdrant
    print("Generating embeddings for ArticleChunks...")
    all_chunks = gdb.execute_query(
        "MATCH (ac:ArticleChunk) RETURN ac.text AS text, ac.chunkId AS chunkId, ac.articleId AS articleId"
    ).records
    print(f"  {len(all_chunks)} chunks to embed")

    BATCH = 100
    for i in range(0, len(all_chunks), BATCH):
        batch = all_chunks[i : i + BATCH]
        texts = [c["text"] for c in batch]
        embeddings = embeddings_api.embed_documents(texts)
        points = [
            PointStruct(
                id=i + j,
                vector=emb,
                payload={"chunkId": c["chunkId"], "articleId": c["articleId"]},
            )
            for j, (c, emb) in enumerate(zip(batch, embeddings))
        ]
        qdrant.upsert(collection_name="article_chunks", points=points)
        if (i + BATCH) % 200 == 0 or i + BATCH >= len(all_chunks):
            print(f"  Embedded {min(i + BATCH, len(all_chunks))}/{len(all_chunks)} chunks")

    print(f"  Done embedding {len(all_chunks)} chunks to Qdrant.")

    # Create NEXT relationships within each article
    print("\nCreating NEXT relationships (linked lists within articles)...")
    article_ids = [
        r["articleId"]
        for r in gdb.execute_query("MATCH (a:Article) RETURN a.articleId AS articleId").records
    ]
    for aid in article_ids:
        gdb.execute_query(
            """
            MATCH (a:Article {articleId: $articleId})-[:HAS_ARTICLE_CHUNK]->(ac:ArticleChunk)
            WITH ac ORDER BY ac.chunkSeqId ASC
            WITH collect(ac) AS chunk_list
            WHERE size(chunk_list) > 1
            CALL apoc.nodes.link(chunk_list, "NEXT", {avoidDuplicates: true})
            RETURN size(chunk_list)
            """,
            articleId=aid,
        )

    # Summary
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    for record in gdb.execute_query(
        "MATCH (n) WHERE n:Article OR n:ArticleChunk RETURN labels(n) AS label, count(n) AS count"
    ).records:
        print(f"  {record['label']}: {record['count']}")

    result = gdb.execute_query(
        "MATCH (c:Company)-[:HAS_ARTICLE]->(a:Article) RETURN c.names AS names, count(a) AS count"
    ).records
    for r in result:
        print(f"  Company {r['names']}: {r['count']} articles linked")

    gdb.close()
    print("\nDone!")


if __name__ == "__main__":
    main()

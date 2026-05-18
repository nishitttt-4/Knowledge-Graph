# SEC Knowledge Graph

An end-to-end pipeline that ingests SEC filings (10-K, 10-Q) and earnings call transcripts into a **Neo4j Knowledge Graph** with vector embeddings in **Qdrant**, then generates institutional-quality equity research reports using LLMs.

## Architecture

```
SEC EDGAR ──> Fetch & Parse ──> Neo4j Knowledge Graph ──> LLM Analysis ──> DOCX Reports
                                       │
                                       ├── Company ──> Form ──> Section ──> SubSection ──> Chunk
                                       │
                                       └── Qdrant (vector embeddings for RAG)
```

**Stack:** Python, Neo4j, Qdrant, OpenAI, DeepSeek, AWS Lambda, Docker

## Features

- **Automated SEC filing ingestion** — Fetches 10-K, 10-Q, and earnings call transcripts from EDGAR, parses them into structured sections, and builds a hierarchical knowledge graph
- **Vector-powered RAG** — Chunks are embedded via OpenAI and indexed in Qdrant for semantic retrieval
- **Research report generation** — Produces institutional-grade analyst reports comparing filings vs. earnings calls across three report types:
  - **Point 3** — 10-Q vs. Earnings Call comparative analysis
  - **Point 4** — Quarter-over-quarter earnings call comparison
  - **Point 6** — Single earnings call deep-dive with financial metrics
- **DOCX output** — Styled Word documents with navy-header tables, alternating row shading, and proper formatting
- **Chatbot UI** — Flask + React web interface for querying the knowledge graph with auto-company-routing
- **AWS Lambda deployment** — Both ingestion and report generation run as serverless Docker containers

## Project Structure

```
.
├── build_kg.py                 # Full KG construction (10-K)
├── build_10q.py                # 10-Q ingestion into KG
├── build_transcript.py         # Earnings call transcript ingestion
├── batch_ingest.py             # Batch fetch + ingest for multiple filings
├── fetch_10q.py                # Generic 10-Q fetcher from SEC EDGAR
├── fetch_10k.py                # 10-K fetcher from SEC EDGAR
├── compare_calls.py            # Report generation pipeline (local)
├── query_kg.py                 # KG query layer (vector search + retrieval)
├── extract_segments.py         # Segment-level financial extraction
├── transfer_to_remote.py       # Transfer local KG to remote Neo4j
├── migrate_to_qdrant.py        # Migrate embeddings to Qdrant
│
├── research-content/           # Lambda for report generation
│   ├── handler.py              # Lambda entry point
│   ├── compare_calls.py        # Report pipeline (Lambda version)
│   ├── Dockerfile
│   └── requirements.txt
│
├── lambda_ingest/              # Lambda for filing ingestion
│   ├── handler.py              # Lambda entry point
│   ├── parse_10k.py            # 10-K parser
│   ├── parse_10q.py            # 10-Q parser
│   ├── parse_transcript.py     # Transcript parser
│   ├── Dockerfile
│   └── requirements.txt
│
├── pipeline/                   # Database utilities
│   ├── DB_cred.py
│   └── kg_pipe.py
│
├── notebooks/                  # Jupyter notebooks
│   ├── kg-construction/        # Step-by-step KG build
│   ├── experiments/            # Cypher/vector chain experiments
│   └── rag-examples/           # RAG QA chain comparisons
│
├── .env.example                # Environment variable template
└── .gitignore
```

## Setup

### Prerequisites

- Python 3.12+
- Neo4j (local or remote)
- Qdrant (for vector embeddings)
- OpenAI API key (for embeddings)
- DeepSeek API key (for report generation, optional — can use OpenAI)

### Installation

```bash
# Clone
git clone https://github.com/nishitttt-4/Knowledge-Graph.git
cd Knowledge-Graph

# Create virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install neo4j openai python-docx python-dotenv qdrant-client langchain-openai

# Configure environment
cp .env.example .env
# Edit .env with your credentials
```

### Environment Variables

```
NEO4J_URI=bolt://localhost:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your_password
NEO4J_DATABASE=neo4j
OPENAI_API_KEY=sk-proj-...
DEEPSEEK_API_KEY=sk-...
```

## Usage

### 1. Fetch and Ingest Filings

```bash
# Fetch a 10-Q from SEC EDGAR
python3 fetch_10q.py --cik 0000320193 --accession 0000320193-25-000005

# Build the knowledge graph
python3 build_kg.py

# Ingest a 10-Q
python3 build_10q.py

# Ingest an earnings call transcript
python3 build_transcript.py

# Batch ingest multiple filings
python3 batch_ingest.py
```

### 2. Generate Research Reports

```bash
# Generate a full analysis for a company (Point 3 + 4 + 6)
python3 compare_calls.py Apple

# Specific quarter
python3 compare_calls.py NVIDIA --year 2026 --quarter Q3

# Specific report type
python3 compare_calls.py Apple --mode point4

# Use OpenAI instead of DeepSeek
python3 compare_calls.py Apple --provider openai --model gpt-4o
```

This produces:
- A Markdown report printed to stdout
- A styled `.docx` file saved locally

### 3. Query the Knowledge Graph

```bash
# Interactive Q&A over filings
python3 query_kg.py
```

## Report Types

### Point 3 — 10-Q vs. Earnings Call
Compares management's discussion in the 10-Q filing against the earnings call transcript. Sections include: Executive Summary, Highlights, Changes in Tone, Management's Discussion Points, Analysts' Discussion Points, Common Topics, Comparison Table, and Investor Insights.

### Point 4 — Comparative Call Analysis
Compares two consecutive earnings calls (current vs. prior quarter). Covers: Highlights, Changes in Tone, Analyst Focus Areas per quarter, Common Focus Areas, How Analysts' Concerns Evolved, Comparison Table, and Investor Insights.

### Point 6 — Single Call Insights
Deep-dive into a single earnings call. Includes: Highlights, Financial Metrics table, Key Takeaways, Key Management Decisions, Analyst Areas of Focus, Potential Downside Risks, and Investor Insights.

## Lambda Deployment

Both ingestion and report generation are deployable as AWS Lambda functions via Docker:

```bash
# Build and deploy ingestion Lambda
cd lambda_ingest
docker buildx build --platform linux/amd64 -t kg-ingest .

# Build and deploy report generation Lambda
cd research-content
docker buildx build --platform linux/amd64 -t earningcall-q .
```

## Knowledge Graph Schema

```
(:Company)-[:FILED]->(:Form)-[:HAS_SECTION]->(:Section)-[:HAS_SUBSECTION]->(:SubSection)-[:HAS_CHUNK]->(:Chunk)
```

- **Company** — SEC registrant (name, CIK, ticker)
- **Form** — Filing document (10-K, 10-Q, Transcript) with fiscal year/quarter metadata
- **Section** — Top-level filing section (Part I Item 1, Part II Item 7, etc.)
- **SubSection** — Named subsection within a section
- **Chunk** — Text chunk with vector embedding stored in Qdrant

## License

Private repository. All rights reserved.
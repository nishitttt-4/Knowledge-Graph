# KG Ingest Lambda

AWS Lambda (Docker) that ingests 10-K / 10-Q SEC filings and earnings call transcripts into Neo4j + Qdrant.

## Build & Push

```bash
# Build Docker image (amd64 for Lambda)
docker buildx build --platform linux/amd64 --provenance=false --output type=docker -t kg-ingest .

# Tag for ECR
aws ecr get-login-password --region ap-southeast-2 | docker login --username AWS --password-stdin 165591881926.dkr.ecr.ap-southeast-2.amazonaws.com
docker tag kg-ingest:latest 165591881926.dkr.ecr.ap-southeast-2.amazonaws.com/kg-ingest:latest
docker push 165591881926.dkr.ecr.ap-southeast-2.amazonaws.com/kg-ingest:latest
```

## Create Lambda

```bash
aws lambda create-function \
    --function-name kg-ingest \
    --package-type Image \
    --code ImageUri=165591881926.dkr.ecr.ap-southeast-2.amazonaws.com/kg-ingest:latest \
    --role arn:aws:iam::165591881926:role/kg-ingest-lambda-role \
    --timeout 300 \
    --memory-size 1024 \
    --region ap-southeast-2 \
    --environment "Variables={NEO4J_URI=bolt://15.135.96.166:7687,NEO4J_USERNAME=neo4j,NEO4J_PASSWORD=<password>,NEO4J_DATABASE=neo4j,OPENAI_API_KEY=<key>,QDRANT_URL=http://15.135.96.166:6333,QDRANT_API_KEY=<key>}"
```

## Invoke — 10-Q / 10-K

```python
import json, boto3

lambda_client = boto3.client("lambda", region_name="ap-southeast-2")

response = lambda_client.invoke(
    FunctionName="kg-ingest",
    InvocationType="RequestResponse",
    Payload=json.dumps({
        "s3_bucket": "your-bucket",
        "s3_key": "filings/US68375N1037_20260428_201523.html",
        "form_type": "10-Q",
        "ticker": "nvda",
        "company_name": "NVIDIA CORP",
        "cik": "1045810",
        "cusip6": "67066G",
        "fiscal_year": 2026,
        "fiscal_quarter": "Q3",
        "period_of_report": "2025-10-26",
        "filing_date": "2025-11-26"
    })
)

result = json.loads(response["Payload"].read())
print(result)
```

## Invoke — Earnings Call Transcript

The transcript must be a JSON file on S3 with `prepared_remarks` and `qa` string fields
(the same format produced by `parse_transcript.py` / `parse_nvidia_transcript.py`).

```python
response = lambda_client.invoke(
    FunctionName="kg-ingest",
    InvocationType="RequestResponse",
    Payload=json.dumps({
        "s3_bucket": "your-bucket",
        "s3_key": "transcripts/apple-transcript-q1-2026.json",
        "form_type": "Transcript",
        "ticker": "aapl",
        "company_name": "APPLE INC",
        "cik": "320193",
        "cusip6": "037833",
        "fiscal_year": 2026,
        "fiscal_quarter": "Q1",
        "period_of_report": "2026-01-29",
        "filing_date": "2026-01-29"
    })
)
```

## Environment Variables

| Variable | Description |
|----------|-------------|
| `NEO4J_URI` | Neo4j bolt URI |
| `NEO4J_USERNAME` | Neo4j username |
| `NEO4J_PASSWORD` | Neo4j password |
| `NEO4J_DATABASE` | Neo4j database name (default: neo4j) |
| `OPENAI_API_KEY` | OpenAI API key (for embeddings) |
| `QDRANT_URL` | Qdrant server URL |
| `QDRANT_API_KEY` | Qdrant API key |

## Event Schema

### Common fields (all form types)

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `s3_bucket` | string | yes | S3 bucket containing the file |
| `s3_key` | string | yes | S3 object key (path to file) |
| `form_type` | string | yes | `"10-K"`, `"10-Q"`, or `"Transcript"` |
| `ticker` | string | yes | Company ticker (e.g. `"nvda"`) |
| `company_name` | string | yes | Company name (e.g. `"NVIDIA CORP"`) |
| `cik` | string | yes | SEC CIK number |
| `cusip6` | string | yes | 6-digit CUSIP |
| `fiscal_year` | int | yes | Fiscal year (e.g. `2026`) |
| `fiscal_quarter` | string | 10-Q / Transcript | Fiscal quarter (e.g. `"Q3"`) |
| `period_of_report` | string | no | Report period date (e.g. `"2025-10-26"`) |
| `filing_date` | string | no | Filing / call date |

### Transcript S3 JSON format

The JSON file on S3 must have this structure:

```json
{
  "event": {"year": 2026, "quarter": 4, "conference_date": "..."},
  "speakers": [
    {"speaker": "spk04", "text": "Greetings and welcome..."},
    {"speaker": "spk02", "text": "Good morning..."}
  ],
  "speaker_name_map_v2": {
    "spk04": {"name": "Melissa", "title": "Operator"},
    "spk02": {"name": "Sandra Coombs", "title": "Senior Vice President, Investor Relations"},
    "spk08": {"name": "Richard Pops", "title": "Chief Executive Officer"}
  }
}
```

The parser auto-detects executives, IR, operator, and analysts from the `title` field.
Speaker turns are split into Prepared Remarks (before Q&A) and Q&A sections.
Each speaker turn / analyst Q&A block becomes a SubSection node in the graph.

## Graph Schema (Transcript)

```
Company -[FILED]-> Form (formType="Transcript")
  Form -[HAS_SECTION]-> Section (prepared_remarks, qa)
    Section -[HAS_SUBSECTION]-> SubSection (speaker turns / QA blocks)
      SubSection -[HAS_CHUNK]-> Chunk (2000-char chunks)
      SubSection -[FIRST_CHUNK]-> Chunk
      Chunk -[NEXT]-> Chunk (linked list)
      Chunk -[PART_OF]-> Form
```

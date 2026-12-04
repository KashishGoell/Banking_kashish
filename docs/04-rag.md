# 04 - Retrieval-Augmented Generation and the Vector Database

## Components

| Part | Choice | Why |
|---|---|---|
| Document store | **Azure Blob Storage**, container `bank-policies` (owned by document-service) | Required by the brief. Versionable, cheap, with access controlled by keys/RBAC. |
| Embeddings | Azure OpenAI `text-embedding-3-small` (1536 dimensions) | Good quality per dollar (USD 0.02 per 1M tokens). |
| Vector DB | **Qdrant v1.12** in a local container, cosine distance, payload indexes on `blob_path` and `document_name` | Fast filtered deletes for re-ingestion, a built-in dashboard for evidence, a simple REST API. |
| Chat | Azure OpenAI `gpt-4.1-mini`, JSON mode | Low cost and latency, strong instruction following. (gpt-4o-mini no longer accepts new deployments.) |

## Documents (`sample-docs/`)

Original, project-specific content for the fictional Aurora Bank. Answers cannot be copied from other teams.

| Document | Format | Pages | Seeded at start-up |
|---|---|---|---|
| savings-account-terms.pdf | PDF | 3 | yes |
| fees-and-charges-schedule.pdf | PDF | 3 | yes |
| personal-loan-eligibility-policy.docx | DOCX | 3 (page breaks) | yes |
| card-dispute-procedure.txt | TXT | 3 (page markers) | yes |
| customer-privacy-policy.txt | TXT | 2 | yes |
| demo-upload/safe-deposit-locker-policy.txt | TXT | 2 | **no**: upload it live in the demo |

`scripts/build_sample_docs.py` regenerates the files.

## Ingestion pipeline (`ingest.py`)

1. **Upload:** an admin uploads through document-service (`POST /documents`). The service validates the type and size, normalises the name, stores the file in `bank-policies`, and saves `upload_date`, `uploaded_by` and `sha256` as blob metadata. It then publishes `document.uploaded`.
2. **Read:** `POST /ai/ingest` (admin), or the `document.uploaded` event, lists the container and downloads each blob.
3. **Extract:** text is extracted per page: real PDF pages (pypdf), DOCX explicit page breaks (python-docx), TXT `--- Page N ---` markers or form feeds.
4. **Chunk:** text is split into sentences, then packed into chunks of up to **600 tokens** (tiktoken). The trailing **80 tokens** of sentences carry over into the next chunk. Chunks may span pages and record `page_start` and `page_end`.
5. **Embed:** chunks are sent to Azure OpenAI in batches of 16. Tokens are logged.
6. **Index:** each point is written to Qdrant with this payload: `document_name`, `blob_path`, `page`, `page_start`, `page_end`, `chunk_id` (e.g. `fees-and-charges-schedule.pdf#c002`), `chunk_index`, `chunk_tokens`, `upload_date`, `content_sha256`, `chunk_size`, `chunk_overlap`, `ingested_at`, `text`.
7. **Re-ingestion without duplicates:**
   * The `ingested_documents` table (ai-db) records the SHA-256 and chunk settings for each blob.
   * **Unchanged** blob: skipped, and the response says `unchanged`.
   * **Changed** blob (new hash or chunk settings): its old points are deleted by `blob_path` filter, then the new ones are written.
   * **Deleted** blob: its points are removed.
   * Point IDs are `uuid5(blob_path | sha | size | overlap | index)`, so even a retried upsert overwrites rather than duplicates.
   * Every run is stored in `ingestion_runs` with a full report.

## Query pipeline (`assistant.answer_policy_question`)

1. The question is masked for PII, embedded, and the **top-k = 2** chunks are retrieved (chosen in E4) by cosine similarity.
2. **Threshold 0.35** (calibrated in E4): if no chunk scores at least that, the reply is *"I could not find this in the bank's documents."* The audit records outcome `NOT_FOUND_BELOW_THRESHOLD` and **0 chat tokens**: the model is never asked to guess.
3. The context is built from passing chunks (≤ 3,000 tokens), each labelled `[document: … | page: … | chunk: …]`, and the prompt is rendered from `rag-answer v3.0`.
4. The chat model answers in JSON. The answer is schema-validated (one repair retry if needed), then grounding-enforced.
5. The response includes the `answer`, the verified `sources` (document, page, chunk ID, blob path, score), `confidence`, retrieval diagnostics (all top-k scores), `usage`, the prompt version and a disclaimer.

## Evidence checklist (D6)

| Evidence | How to capture it |
|---|---|
| Blob container screenshot | Azure Portal → Storage account → Containers → `bank-policies` (5 documents, then 6 after the demo upload) |
| Ingestion logs | `docker compose logs seed` and `docker compose logs ai-assistant-service \| findstr ingestion_` (look for the `ingestion_document` and `ingestion_completed` events with chunk counts) |
| Vector DB collection with chunk count | http://localhost:6333/dashboard → collection `bank_policies`, or UI **Knowledge base** (points per document), or `GET /ai/vector-stats` |
| Re-ingestion without duplicates | Run ingestion twice: the second report says `unchanged: 5` and the point count is unchanged (also checked by the smoke test) |
| 10 test questions with cited answers + 2 "not found" | `docker compose exec ai-assistant-service python experiments.py --only E1` → `eval/results/E1_prompt_design.csv` (v3.0 rows), or ask them in the UI |
| Smoke test report | `docker compose --profile test run --rm smoke` → `docs/evidence/smoke-test-results.md` |

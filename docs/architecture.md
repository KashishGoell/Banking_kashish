# Architecture: Aurora Bank AI-Enabled Microservices

## 1. Context and goals

A mid-sized retail bank is replacing its monolith with microservices and adding a customer-facing AI assistant. This prototype proves four things end to end:

* clear service boundaries, each service owning its own data
* safe money movement: atomic, idempotent and event-driven
* a grounded RAG assistant over bank documents held in Azure Blob Storage
* governance and guardrails around every model call

Azure is used **only** for Azure OpenAI (chat and embeddings) and Azure Blob Storage. Everything else runs locally under Docker Compose.

## 2. Service diagram

```mermaid
flowchart LR
  U[Browser<br/>glassmorphism SPA] -->|/api| W[web-ui<br/>nginx]
  P[Postman / curl] --> G
  W --> G[api-gateway<br/>routing · JWT check · rate limit · correlation id]
  G -->|validate token| A[auth-service]
  G --> C[customer-service]
  G --> AC[account-service]
  G --> T[transaction-service]
  G --> N[notification-service]
  G --> D[document-service]
  G --> AI[ai-assistant-service]
  AC -->|REST: profile exists?| C
  T -->|REST /internal + token| AC
  T -->|outbox → transfer.completed| MQ[(RabbitMQ<br/>bank.events)]
  A -->|user.login| MQ
  D -->|document.uploaded / deleted| MQ
  MQ --> N
  MQ -->|auto re-ingest| AI
  D --> BLOB[(Azure Blob Storage<br/>bank-policies)]
  AI -->|ingest: read blobs| BLOB
  AI -->|chat + embeddings| AOAI[(Azure OpenAI)]
  AI --> Q[(Qdrant<br/>bank_policies)]
  AI -->|tool calls with user JWT| AC
  AI -->|tool calls with user JWT| T
  A --- ADB[(auth-db)]
  C --- CDB[(customer-db)]
  AC --- ACDB[(account-db)]
  T --- TDB[(transaction-db)]
  N --- NDB[(notification-db)]
  AI --- AIDB[(ai-db: audit)]
```

## 3. Data ownership

Each service owns its store. No service reads another service's database: data crosses a boundary only through REST or events. Every Postgres database runs in its own container with its own volume.

| Service | Owns | Store | Key tables / objects |
|---|---|---|---|
| api-gateway | nothing (stateless; in-memory token cache and rate-limit windows) | none | - |
| auth-service | identities, credentials, roles | `auth-db` (Postgres) | `users` (PBKDF2-SHA256 hashes; role CUSTOMER/ADMIN) |
| customer-service | profile and KYC status | `customer-db` | `customers` (only the last 4 characters of the ID number are stored) |
| account-service | accounts and **balances** | `account-db` | `accounts` (`CHECK balance >= 0`), `balance_operations` (idempotency ledger) |
| transaction-service | transaction history, idempotency keys, outbox | `transaction-db` | `transactions`, `requests`, `outbox` |
| notification-service | notifications | `notification-db` + `/app/data/notifications.log` | `notifications` (unique key per event → idempotent consumer) |
| document-service | policy documents | **Azure Blob Storage** container `bank-policies` | blobs plus metadata (`upload_date`, `uploaded_by`, `sha256`) |
| ai-assistant-service | vectors, audit, escalations, ingestion state | **Qdrant** `bank_policies` + `ai-db` | points (vector + metadata), `audit_log`, `escalations`, `ingested_documents`, `ingestion_runs` |

**Why one database per service?** If two services shared a schema, a change for one would break the other. They would also deploy in lock-step, and one service's load or locks could take down the other. Ownership also enforces the business rule: only account-service can change a balance.

## 4. Inter-service rules (as implemented)

* **Synchronous calls** are REST over HTTP with explicit timeouts: gateway 15 s (AI 120 s, documents 60 s), service-to-service 5-10 s. Errors are translated into structured JSON: 503 when unreachable, 504 on timeout, downstream 4xx passed through.
* **Uniform errors:** every service returns `{"error": {"code", "message", "correlation_id", "details?"}}`, including on validation errors (422) and unhandled exceptions (500).
* **Correlation ID:** the gateway accepts or creates `X-Correlation-ID`. Each service stores it in a context variable, writes it into every JSON log line, forwards it downstream, copies it into events and audit rows, and returns it in the response header.
* **/health** on every service reports its dependency state (database, broker consumer, Blob, vector DB, Azure configuration). `GET /health/services` on the gateway aggregates them. Compose uses the health checks to order startup.
* **Internal endpoints** (`/internal/*`) need an `X-Internal-Token` shared only between services, and the gateway refuses to route them.

## 5. Money movement and event flow

```mermaid
sequenceDiagram
  autonumber
  participant Cl as Client
  participant G as api-gateway
  participant T as transaction-service
  participant AC as account-service
  participant MQ as RabbitMQ
  participant N as notification-service
  Cl->>G: POST /transactions/transfer {requestId, source, destination, amount}
  G->>G: validate JWT via auth-service (30 s cache) · rate limit
  G->>T: forward (+ X-Correlation-ID)
  T->>T: requestId already in `requests`? → return stored response (idempotent: true)
  T->>AC: POST /internal/balance/transfer {request_id, user_id, ...}
  AC->>AC: one DB transaction: lock both rows (ordered) · check owner & funds · debit · credit · insert balance_operations(request_id)
  AC-->>T: balances (replays return the stored result)
  T->>T: one DB transaction: 2 ledger rows + requests row + outbox event
  T-->>Cl: 200 COMPLETED · notification "queued"
  T--)MQ: outbox publisher → transfer.completed (persistent, publisher confirms)
  MQ--)N: notification.events queue (durable, DLQ)
  N->>N: insert sender + receiver notifications (unique key → idempotent)
```

* **Atomicity:** both balance updates happen in a single Postgres transaction with `SELECT … FOR UPDATE`, and a `CHECK (balance >= 0)` constraint backs this up.
* **Idempotency (two layers):** transaction-service stores the response for each `requestId`. The same id with a different payload gets **409**. account-service separately records `request_id` in `balance_operations`, so a retry after a crash between the two services still cannot double-debit.
* **If notification-service is down:** the transfer still succeeds. The event waits in the durable queue and is processed when the consumer reconnects. If RabbitMQ itself is down, the event stays in the transactional **outbox** and is retried every 3 seconds. No event is lost and the client never waits.

## 6. AI flow

```mermaid
flowchart TB
  Q[POST /ai/chat] --> RL{per-user rate limit<br/>10/min} --> SZ{size ≤ 2000 chars<br/>≤ 500 tokens}
  SZ --> PII[mask card · Aadhaar · phone · email · PAN]
  PII --> INJ{injection?} -->|yes| B1[blocked + audit]
  INJ -->|no| H{asks for a human?} -->|yes| E1[escalation ticket + audit]
  H -->|no| SC{scope: action · other customer's data · advice · off-topic} -->|refuse| R1[refusal + audit]
  SC -->|ok| IT{"explain my transactions"?}
  IT -->|yes| TOOL[function calling<br/>list_my_accounts → get_recent_transactions<br/>ownership validated with the user's JWT]
  IT -->|no| EMB[embed question<br/>Azure OpenAI embeddings] --> VS[Qdrant top-k cosine]
  VS --> TH{best score ≥ threshold?} -->|no| NF["not found" - chat model NOT called]
  TH -->|yes| PR[prompt template rag-answer v3.0<br/>context ≤ 3000 tokens] --> LLM[Azure OpenAI chat<br/>JSON mode · retry/back-off]
  LLM --> V[validate JSON schema → repair once] --> GR{citations ⊂ retrieved chunks?}
  GR -->|no| NF2[withheld: no source, no answer]
  GR -->|yes| CF{confidence ≥ 0.5?} -->|no| E2[answer + escalation ticket]
  CF -->|yes| OUT[mask output PII/account numbers · disclaimer · usage · audit]
```

**Ingestion** (`POST /ai/ingest`, or automatically on a `document.uploaded` event): list blobs in `bank-policies` → download → SHA-256 → skip if unchanged → extract text per page (PDF pages, DOCX page breaks, TXT page markers) → sentence-aware 600-token chunks with 80-token overlap → Azure OpenAI embeddings (batches of 16) → delete the blob's old points → upsert new points with deterministic UUIDs. Each point's metadata holds the document name, blob path, page, page range, chunk ID, upload date, content hash and chunk settings. Blobs deleted from the container have their points removed.

## 7. Security

| Concern | Control |
|---|---|
| Authentication | HS256 JWT (8 h, issuer `aurora-auth`, `jti`), validated by auth-service at the gateway (which also checks the user still exists and the role is unchanged). Each service re-verifies the signature (defence in depth). |
| Authorisation | Ownership checks on every account, statement and money movement (403). Document management and AI admin endpoints require ADMIN. Self-registration can only create CUSTOMER. The admin account comes from `.env`. |
| Secrets | Only in `.env` (git-ignored) and passed into containers as environment variables. Each service receives only the variables it needs. Containers run as a non-root user. |
| Data minimisation | Only the last 4 characters of ID numbers are stored. Other customers' account numbers are masked in events and transfer responses, and a receiver's balance is never shown to the sender. The LLM receives masked questions and minimised tool data. |
| Abuse | Gateway rate limit (300/min per user, 20/min per IP on login/register) plus a separate AI limit (10/min per user). |

## 8. Deployment

Docker Compose starts 18 containers: 8 services, the web UI, 6 Postgres instances, RabbitMQ, Qdrant and the one-shot `seed`. Each service has its own Dockerfile and pinned requirements, based on `python:3.12-slim` and running as non-root. Compose health checks and `depends_on: service_healthy` give a deterministic start order. A single `docker compose up -d --build` brings up the whole system from a clean clone.

**Path to a managed environment (e.g. Azure Container Apps or AKS):**

| Area | Compose today | Managed target |
|---|---|---|
| Secrets | `.env` | Azure Key Vault + managed identity (no keys at all for Azure OpenAI / Blob via Entra ID RBAC) |
| Databases | Postgres containers | Azure Database for PostgreSQL Flexible Server, one database per service |
| Broker | RabbitMQ container | Azure Service Bus topics (same outbox pattern) |
| Vectors | Qdrant container | Qdrant Cloud or Azure AI Search |
| Scaling | single replica | horizontal autoscaling per service. Gateway token cache and rate limits move to Azure Cache for Redis. |
| Ingress / auth | gateway + HS256 | Azure API Management or Front Door, with Entra ID / RS256 JWKS |
| Monitoring | JSON logs with correlation IDs | Azure Monitor / Application Insights (OpenTelemetry), alerts on 5xx, latency, token spend and guardrail-block rate |

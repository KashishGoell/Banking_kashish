"""ai-assistant-service: chat endpoint, RAG pipeline, prompt management, guardrails and audit log.
Owns: Qdrant collection `bank_policies` (vectors) + Postgres `ai` database (audit, escalations, ingestion state)."""
import asyncio
import json
import logging
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

import aio_pika
from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, Field

from assistant import Assistant
from audit import AuditStore
from config import get_settings
from core import create_app, current_user, log_event, make_pool, require_admin
from llm import AzureLLM, LLMContentFiltered, LLMError, LLMNotConfigured
from prompts import PromptRegistry
from tokens import count_tokens
from vectorstore import VectorStore
from ingest import Ingestor

settings = get_settings()
state: dict = {}


class RateLimiter:
    """Per-user sliding-window limit on the AI endpoints (AI_RATE_LIMIT_PER_MINUTE)."""

    def __init__(self, limit: int):
        self.limit = limit
        self.windows: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, user_id: str) -> None:
        now = time.monotonic()
        with self.lock:
            w = self.windows[user_id]
            while w and now - w[0] > 60:
                w.popleft()
            if len(w) >= self.limit:
                retry = int(60 - (now - w[0])) + 1
                log_event("ai_rate_limited", level=logging.WARNING, user_id=user_id, limit=self.limit)
                raise HTTPException(429, f"AI assistant rate limit reached ({self.limit} requests per minute). Try again in {retry}s.",
                                    headers={"Retry-After": str(retry)})
            w.append(now)


async def document_event_consumer():
    """Auto re-ingest when document-service publishes document.uploaded / document.deleted."""
    while True:
        try:
            connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=5)
            async with connection:
                channel = await connection.channel()
                exchange = await channel.declare_exchange("bank.events", aio_pika.ExchangeType.TOPIC, durable=True)
                queue = await channel.declare_queue("ai.document.events", durable=True)
                for key in ("document.uploaded", "document.deleted"):
                    await queue.bind(exchange, routing_key=key)
                log_event("document_consumer_started")
                async with queue.iterator() as messages:
                    async for message in messages:
                        async with message.process():
                            event = json.loads(message.body)
                            await asyncio.sleep(1)  # let bursts of uploads settle
                            try:
                                report = await asyncio.to_thread(state["ingestor"].run, f"event:{event.get('event_type')}")
                                log_event("auto_ingest_completed", trigger=event.get("event_type"), blob=event.get("blob_name"), summary=report["summary"])
                            except Exception as exc:
                                log_event("auto_ingest_failed", level=logging.WARNING, error=f"{exc.__class__.__name__}: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event("document_consumer_reconnecting", level=logging.WARNING, error=exc.__class__.__name__)
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_):
    pool = make_pool(settings.database_url)
    audit = AuditStore(pool)
    audit.init()
    llm = AzureLLM(settings)
    store = VectorStore(settings.qdrant_url, settings.embedding_dim)
    for attempt in range(30):
        try:
            store.ensure(settings.qdrant_collection)
            break
        except Exception as exc:
            log_event("qdrant_waiting", level=logging.WARNING, attempt=attempt, error=exc.__class__.__name__)
            await asyncio.sleep(2)
    prompts = PromptRegistry(settings.prompts_dir)
    state.update(pool=pool, audit=audit, llm=llm, store=store, prompts=prompts,
                 ingestor=Ingestor(settings, llm, store, pool), limiter=RateLimiter(settings.ai_rate_limit_per_minute),
                 assistant=Assistant(settings, llm, store, prompts, audit))
    if not settings.azure_configured:
        log_event("azure_openai_not_configured", level=logging.WARNING)
    task = asyncio.create_task(document_event_consumer()) if settings.auto_ingest_on_upload else None
    yield
    if task:
        task.cancel()
    pool.close()


app = create_app("Aurora AI Assistant Service", lifespan)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1)
    top_k: int | None = Field(default=None, ge=1, le=10)


class ExplainRequest(BaseModel):
    account_id: int | None = None
    limit: int = Field(default=3, ge=1, le=10)
    question: str | None = None


class IngestRequest(BaseModel):
    force: bool = False


def check_input(question: str) -> None:
    """LLM fundamentals: enforce a maximum input size before anything reaches the model."""
    if len(question) > settings.max_input_chars:
        raise HTTPException(413, f"Question is too long: {len(question)} characters (limit {settings.max_input_chars}). Please shorten it.")
    tokens = count_tokens(question)
    if tokens > settings.max_input_tokens:
        raise HTTPException(413, f"Question is too long: {tokens} tokens (limit {settings.max_input_tokens}).")


@app.get("/health")
def health():
    vector, points = "down", None
    try:
        points = state["store"].count(settings.qdrant_collection)
        vector = "up"
    except Exception:
        pass
    try:
        with state["pool"].connection() as conn:
            conn.execute("SELECT 1")
        db = "up"
    except Exception:
        db = "down"
    status = "healthy" if vector == "up" and db == "up" else "degraded"
    return {"status": status, "service": "ai-assistant-service", "vector_db": vector, "vector_points": points, "audit_db": db,
            "azure_openai_configured": settings.azure_configured, "blob_storage_configured": settings.blob_configured,
            "azure_openai_is_azure_host": any(h in settings.azure_openai_endpoint for h in (".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com")),
            "blob_is_azure_host": ".blob.core.windows.net" in settings.azure_storage_connection_string
                                  or "EndpointSuffix=core.windows.net" in settings.azure_storage_connection_string,
            "chat_deployment": settings.azure_openai_chat_deployment, "embedding_deployment": settings.azure_openai_embedding_deployment}


@app.post("/ai/chat")
def chat(body: ChatRequest, user: dict = Depends(current_user)):
    state["limiter"].check(user["user_id"])
    check_input(body.question)
    try:
        return state["assistant"].chat(user, body.question, body.top_k)
    except LLMNotConfigured as exc:
        raise HTTPException(503, str(exc))
    except LLMError as exc:
        resp = state["assistant"].handle_llm_error(user, "/ai/chat", body.question, exc)
        if isinstance(exc, LLMContentFiltered):
            return resp
        raise HTTPException(exc.status_code, resp["answer"])


@app.post("/ai/explain-transactions")
def explain(body: ExplainRequest, user: dict = Depends(current_user)):
    state["limiter"].check(user["user_id"])
    if body.question:
        check_input(body.question)
    try:
        return state["assistant"].explain(user, body.account_id, body.limit, body.question)
    except LLMNotConfigured as exc:
        raise HTTPException(503, str(exc))
    except LLMError as exc:
        resp = state["assistant"].handle_llm_error(user, "/ai/explain-transactions", body.question or "explain transactions", exc)
        if isinstance(exc, LLMContentFiltered):
            return resp
        raise HTTPException(exc.status_code, resp["answer"])


@app.post("/ai/ingest")
def ingest(body: IngestRequest | None = None, admin: dict = Depends(require_admin)):
    try:
        return state["ingestor"].run(f"admin:{admin['user_id']}", force=bool(body and body.force))
    except LLMNotConfigured as exc:
        raise HTTPException(503, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except LLMError as exc:
        raise HTTPException(exc.status_code, str(exc))


@app.get("/ai/ingest/runs")
def ingest_runs(limit: int = Query(10, ge=1, le=100), _: dict = Depends(require_admin)):
    return {"runs": state["ingestor"].runs(limit)}


@app.get("/ai/vector-stats")
def vector_stats(_: dict = Depends(require_admin)):
    return state["store"].stats(settings.qdrant_collection)


@app.get("/ai/audit")
def audit_log(user: dict = Depends(current_user), limit: int = Query(50, ge=1, le=500), outcome: str | None = None):
    scope = None if user["role"] == "ADMIN" else user["user_id"]
    return {"scope": "all" if scope is None else "mine", "entries": state["audit"].entries(scope, limit, outcome)}


@app.get("/ai/usage")
def usage(_: dict = Depends(require_admin)):
    return state["audit"].usage_summary(settings)


@app.get("/ai/escalations")
def escalations(_: dict = Depends(require_admin)):
    return {"escalations": state["audit"].escalations()}


@app.get("/ai/prompts")
def prompts(_: dict = Depends(current_user)):
    return {"active": {"rag-answer": settings.prompt_rag_version, "transaction-explainer": settings.prompt_transactions_version},
            "templates": state["prompts"].catalog()}


@app.get("/ai/config")
def config(_: dict = Depends(current_user)):
    s = settings
    return {
        "chat_deployment": s.azure_openai_chat_deployment, "embedding_deployment": s.azure_openai_embedding_deployment,
        "api_version": s.azure_openai_api_version, "vector_db": {"engine": "qdrant", "collection": s.qdrant_collection},
        "rag": {"chunk_size_tokens": s.chunk_size_tokens, "chunk_overlap_tokens": s.chunk_overlap_tokens, "top_k": s.top_k,
                "similarity_threshold": s.similarity_threshold, "max_context_tokens": s.max_context_tokens},
        "generation": {"policy_qa": {"temperature": s.temperature, "top_p": s.top_p, "max_tokens": s.max_output_tokens},
                       "transaction_explanation": {"temperature": s.explain_temperature, "top_p": s.top_p, "max_tokens": s.explain_max_output_tokens}},
        "limits": {"max_input_chars": s.max_input_chars, "max_input_tokens": s.max_input_tokens,
                   "rate_limit_per_minute": s.ai_rate_limit_per_minute, "escalation_confidence": s.escalation_confidence},
        "prompts": {"rag-answer": s.prompt_rag_version, "transaction-explainer": s.prompt_transactions_version},
        "pricing_usd_per_1m_tokens": {"input": s.price_input_per_1m, "output": s.price_output_per_1m, "embedding": s.price_embedding_per_1m},
    }

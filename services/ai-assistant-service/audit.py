"""Audit store (Postgres `ai` database + JSONL file). Only masked text is ever written - never raw user input."""
import json
import os
import uuid
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from core import correlation_id_var, log_event

AUDIT_FILE = "/app/data/audit.jsonl"

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id                  BIGSERIAL PRIMARY KEY,
    ts                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id             TEXT NOT NULL,
    correlation_id      TEXT,
    endpoint            TEXT NOT NULL,
    mode                TEXT,
    prompt_template     TEXT,
    model_deployment    TEXT,
    embedding_deployment TEXT,
    masked_question     TEXT,
    pii_types           JSONB NOT NULL DEFAULT '[]',
    prompt_tokens       INT NOT NULL DEFAULT 0,
    completion_tokens   INT NOT NULL DEFAULT 0,
    total_tokens        INT NOT NULL DEFAULT 0,
    embedding_tokens    INT NOT NULL DEFAULT 0,
    estimated_cost_usd  NUMERIC(12,8) NOT NULL DEFAULT 0,
    latency_ms          NUMERIC(10,1),
    retrieved_sources   JSONB NOT NULL DEFAULT '[]',
    top_score           NUMERIC(6,4),
    tool_calls          JSONB NOT NULL DEFAULT '[]',
    guardrail_outcome   TEXT NOT NULL,
    guardrail_details   JSONB NOT NULL DEFAULT '{}',
    confidence          NUMERIC(4,3),
    escalated           BOOLEAN NOT NULL DEFAULT false,
    parameters          JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id, ts DESC);
CREATE TABLE IF NOT EXISTS escalations (
    ticket_id       TEXT PRIMARY KEY,
    ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id         TEXT NOT NULL,
    correlation_id  TEXT,
    reason          TEXT NOT NULL,
    masked_question TEXT,
    status          TEXT NOT NULL DEFAULT 'OPEN'
);
CREATE TABLE IF NOT EXISTS ingested_documents (
    collection    TEXT NOT NULL,
    blob_path     TEXT NOT NULL,
    document_name TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    etag          TEXT,
    chunk_size    INT NOT NULL,
    chunk_overlap INT NOT NULL,
    chunks        INT NOT NULL,
    pages         INT NOT NULL,
    upload_date   TEXT,
    ingested_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (collection, blob_path)
);
CREATE TABLE IF NOT EXISTS ingestion_runs (
    id            BIGSERIAL PRIMARY KEY,
    ts            TIMESTAMPTZ NOT NULL DEFAULT now(),
    triggered_by  TEXT NOT NULL,
    collection    TEXT NOT NULL,
    report        JSONB NOT NULL
);
"""

AUDIT_FIELDS = ["id", "ts", "user_id", "correlation_id", "endpoint", "mode", "prompt_template", "model_deployment",
                "embedding_deployment", "masked_question", "pii_types", "prompt_tokens", "completion_tokens", "total_tokens",
                "embedding_tokens", "estimated_cost_usd", "latency_ms", "retrieved_sources", "top_score", "tool_calls",
                "guardrail_outcome", "guardrail_details", "confidence", "escalated", "parameters"]


class AuditStore:
    def __init__(self, pool):
        self.pool = pool
        os.makedirs(os.path.dirname(AUDIT_FILE), exist_ok=True)

    def init(self):
        with self.pool.connection() as conn:
            conn.execute(SCHEMA)

    def record(self, **entry) -> int:
        entry.setdefault("correlation_id", correlation_id_var.get())
        cols = [c for c in AUDIT_FIELDS if c not in ("id", "ts") and c in entry]
        values = [Jsonb(entry[c]) if isinstance(entry[c], (list, dict)) else entry[c] for c in cols]
        with self.pool.connection() as conn:
            row = conn.execute(f"INSERT INTO audit_log({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))}) RETURNING id, ts",
                               values).fetchone()
        line = {"audit_id": row[0], "ts": row[1].isoformat(), **{c: entry[c] for c in cols}}
        with open(AUDIT_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, default=str) + "\n")
        log_event("ai_audit", audit_id=row[0], user_id=entry.get("user_id"), outcome=entry.get("guardrail_outcome"),
                  total_tokens=entry.get("total_tokens", 0), template=entry.get("prompt_template"))
        return row[0]

    def escalate(self, user_id: str, reason: str, masked_question: str) -> str:
        ticket = "ESC-" + uuid.uuid4().hex[:8].upper()
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO escalations(ticket_id,user_id,correlation_id,reason,masked_question) VALUES (%s,%s,%s,%s,%s)",
                         (ticket, user_id, correlation_id_var.get(), reason, masked_question))
        log_event("ai_escalation", ticket=ticket, user_id=user_id, reason=reason)
        return ticket

    def entries(self, user_id: str | None, limit: int = 100, outcome: str | None = None) -> list[dict]:
        sql = f"SELECT {','.join(AUDIT_FIELDS)} FROM audit_log WHERE 1=1"
        params: list = []
        if user_id:
            sql += " AND user_id=%s"
            params.append(user_id)
        if outcome:
            sql += " AND guardrail_outcome=%s"
            params.append(outcome)
        sql += " ORDER BY id DESC LIMIT %s"
        params.append(limit)
        with self.pool.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(zip(AUDIT_FIELDS, r))
            for k in ("estimated_cost_usd", "latency_ms", "top_score", "confidence"):
                d[k] = float(d[k]) if d[k] is not None else None
            out.append(d)
        return out

    def escalations(self, limit: int = 100) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT ticket_id,ts,user_id,correlation_id,reason,masked_question,status FROM escalations ORDER BY ts DESC LIMIT %s", (limit,)).fetchall()
        keys = ["ticket_id", "ts", "user_id", "correlation_id", "reason", "masked_question", "status"]
        return [dict(zip(keys, r)) for r in rows]

    def usage_summary(self, settings) -> dict:
        with self.pool.connection() as conn:
            total = conn.execute("""
                SELECT count(*), coalesce(sum(prompt_tokens),0), coalesce(sum(completion_tokens),0), coalesce(sum(total_tokens),0),
                       coalesce(sum(embedding_tokens),0), coalesce(sum(estimated_cost_usd),0), coalesce(avg(latency_ms),0)
                FROM audit_log""").fetchone()
            model_rows = conn.execute("""
                SELECT count(*), coalesce(avg(prompt_tokens),0), coalesce(avg(completion_tokens),0), coalesce(avg(embedding_tokens),0),
                       coalesce(avg(estimated_cost_usd),0), coalesce(avg(latency_ms),0)
                FROM audit_log WHERE total_tokens > 0""").fetchone()
            by_outcome = conn.execute("SELECT guardrail_outcome, count(*) FROM audit_log GROUP BY 1 ORDER BY 2 DESC").fetchall()
            by_mode = conn.execute("""SELECT coalesce(mode,'-'), count(*), coalesce(avg(NULLIF(total_tokens,0)),0), coalesce(avg(estimated_cost_usd),0)
                                      FROM audit_log GROUP BY 1 ORDER BY 2 DESC""").fetchall()
        requests, p, c, t, e, cost, lat = total
        n_model, avg_p, avg_c, avg_e, avg_cost_model, avg_lat_model = model_rows
        avg_cost_all = float(cost) / requests if requests else 0.0
        return {
            "requests": requests,
            "requests_that_called_the_model": n_model,
            "tokens": {"prompt": int(p), "completion": int(c), "total": int(t), "embedding": int(e)},
            "average_per_model_call": {"prompt_tokens": round(float(avg_p), 1), "completion_tokens": round(float(avg_c), 1),
                                       "embedding_tokens": round(float(avg_e), 1), "latency_ms": round(float(avg_lat_model), 1)},
            "estimated_cost_usd": {"total": round(float(cost), 6),
                                   "per_1000_questions_all_traffic": round(avg_cost_all * 1000, 4),
                                   "per_1000_questions_model_answered": round(float(avg_cost_model) * 1000, 4)},
            "pricing_usd_per_1m_tokens": {"input": settings.price_input_per_1m, "output": settings.price_output_per_1m,
                                          "embedding": settings.price_embedding_per_1m},
            "by_outcome": [{"outcome": o, "count": n} for o, n in by_outcome],
            "by_mode": [{"mode": m, "count": n, "avg_total_tokens": round(float(a), 1), "avg_cost_usd": round(float(ac), 8)} for m, n, a, ac in by_mode],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

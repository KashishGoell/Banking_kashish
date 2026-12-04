"""transaction-service: deposit, withdraw, transfer and statements. Owns the `transactions` database.

* Idempotency: every money movement has a request id. A replayed transfer returns the stored response and is never
  applied twice (checked here and again inside account-service).
* Events: ledger rows and the `transfer.completed` event are written in ONE database transaction (transactional
  outbox). A background publisher pushes outbox rows to RabbitMQ, so the API never waits for notification-service and
  no event is lost if RabbitMQ or notification-service is down.
"""
import asyncio
import hashlib
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
from fastapi import Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from core import (correlation_id_var, create_app, current_user, downstream_error, forward_headers, log_event,
                  make_pool, mask_account)
from events import EventBus, new_event

ACCOUNT_SERVICE_URL = os.getenv("ACCOUNT_SERVICE_URL", "http://account-service:8000")
pool = None
bus = EventBus()
outbox_signal: asyncio.Event | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id                    BIGSERIAL PRIMARY KEY,
    txn_ref               TEXT UNIQUE NOT NULL,
    request_id            TEXT NOT NULL,
    account_id            INT NOT NULL,
    account_number        TEXT NOT NULL,
    user_id               TEXT NOT NULL,
    txn_type              TEXT NOT NULL CHECK (txn_type IN ('DEPOSIT','WITHDRAWAL','TRANSFER_OUT','TRANSFER_IN')),
    amount                NUMERIC(14,2) NOT NULL,
    balance_after         NUMERIC(14,2) NOT NULL,
    counterparty_account  TEXT,
    description           TEXT NOT NULL DEFAULT '',
    correlation_id        TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (request_id, account_id, txn_type)
);
CREATE INDEX IF NOT EXISTS idx_txn_account_time ON transactions(account_id, created_at DESC);
CREATE TABLE IF NOT EXISTS requests (
    request_id   TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    operation    TEXT NOT NULL,
    fingerprint  TEXT NOT NULL,
    response     JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS outbox (
    id            BIGSERIAL PRIMARY KEY,
    event_id      TEXT UNIQUE NOT NULL,
    routing_key   TEXT NOT NULL,
    payload       JSONB NOT NULL,
    attempts      INT NOT NULL DEFAULT 0,
    published_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

Money = Field(gt=0, le=Decimal("1000000"), max_digits=12, decimal_places=2)


# ------------------------------------------------------------------ outbox publisher
def _claim_outbox(limit: int = 50):
    with pool.connection() as conn:
        return conn.execute("SELECT id,routing_key,payload FROM outbox WHERE published_at IS NULL ORDER BY id LIMIT %s", (limit,)).fetchall()


def _mark(ids_ok: list[int], ids_failed: list[int]):
    with pool.connection() as conn:
        if ids_ok:
            conn.execute("UPDATE outbox SET published_at=now(), attempts=attempts+1 WHERE id = ANY(%s)", (ids_ok,))
        if ids_failed:
            conn.execute("UPDATE outbox SET attempts=attempts+1 WHERE id = ANY(%s)", (ids_failed,))


async def outbox_publisher():
    while True:
        try:
            outbox_signal.clear()
            rows = await asyncio.to_thread(_claim_outbox)
            ok, failed = [], []
            for row_id, routing_key, payload in rows:
                try:
                    token = correlation_id_var.set(payload.get("correlation_id") or "-")
                    await asyncio.wait_for(bus.publish(routing_key, payload), timeout=5)
                    correlation_id_var.reset(token)
                    ok.append(row_id)
                except Exception as exc:
                    failed.append(row_id)
                    log_event("outbox_publish_retry", level=logging.WARNING, outbox_id=row_id, error=exc.__class__.__name__)
                    break
            if ok or failed:
                await asyncio.to_thread(_mark, ok, failed)
        except Exception as exc:
            log_event("outbox_loop_error", level=logging.WARNING, error=exc.__class__.__name__)
        try:
            await asyncio.wait_for(outbox_signal.wait(), timeout=3)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(_):
    global pool, outbox_signal
    pool = make_pool()
    with pool.connection() as conn:
        conn.execute(SCHEMA)
    outbox_signal = asyncio.Event()
    task = asyncio.create_task(outbox_publisher())
    yield
    task.cancel()
    await bus.close()
    pool.close()


app = create_app("Aurora Transaction Service", lifespan)


class AmountRequest(BaseModel):
    account_id: int
    amount: Decimal = Money
    description: str = Field(default="", max_length=140)
    requestId: str | None = Field(default=None, min_length=8, max_length=100)


class TransferRequest(BaseModel):
    requestId: str = Field(min_length=8, max_length=100, description="Client-generated idempotency key")
    source_account_id: int
    destination_account_id: int | None = None
    destination_account_number: str | None = Field(default=None, max_length=20)
    amount: Decimal = Money
    description: str = Field(default="", max_length=140)


@app.get("/health")
def health():
    try:
        with pool.connection() as conn:
            pending = conn.execute("SELECT count(*) FROM outbox WHERE published_at IS NULL").fetchone()[0]
        return {"status": "healthy", "service": "transaction-service", "database": "up", "outbox_pending": pending}
    except Exception:
        return {"status": "degraded", "service": "transaction-service", "database": "down"}


async def call_account(path: str, payload: dict) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{ACCOUNT_SERVICE_URL}{path}", json=payload, headers=forward_headers(internal=True))
    except httpx.TimeoutException:
        raise HTTPException(504, "account-service timed out")
    except httpx.RequestError:
        raise HTTPException(503, "account-service is unavailable")
    if resp.status_code >= 400:
        raise downstream_error(resp)
    return resp.json()


def _ledger_row(conn, *, request_id, account_id, account_number, user_id, txn_type, amount, balance_after, counterparty=None, description=""):
    conn.execute(
        """INSERT INTO transactions(txn_ref,request_id,account_id,account_number,user_id,txn_type,amount,balance_after,
                                    counterparty_account,description,correlation_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (request_id,account_id,txn_type) DO NOTHING""",
        ("TXN-" + uuid.uuid4().hex[:12].upper(), request_id, account_id, account_number, user_id, txn_type, amount,
         balance_after, counterparty, description, correlation_id_var.get()),
    )


async def _simple_movement(kind: str, body: AmountRequest, user: dict):
    request_id = body.requestId or f"{kind.lower()}-{uuid.uuid4()}"
    path = "/internal/balance/deposit" if kind == "DEPOSIT" else "/internal/balance/withdraw"
    result = await call_account(path, {"request_id": request_id, "user_id": user["user_id"], "account_id": body.account_id, "amount": str(body.amount)})
    description = body.description or ("Cash deposit" if kind == "DEPOSIT" else "Cash withdrawal")

    def record():
        with pool.connection() as conn:
            _ledger_row(conn, request_id=request_id, account_id=result["account_id"], account_number=result["account_number"],
                        user_id=user["user_id"], txn_type=kind, amount=body.amount, balance_after=result["balance"], description=description)

    await asyncio.to_thread(record)
    log_event("money_movement", kind=kind, account_id=body.account_id, replay=result.get("idempotent_replay"))
    return {"status": "COMPLETED", "type": kind, "requestId": request_id, "account_id": result["account_id"],
            "amount": float(body.amount), "balance": result["balance"], "idempotent": result.get("idempotent_replay", False)}


@app.post("/transactions/deposit")
async def deposit(body: AmountRequest, user: dict = Depends(current_user)):
    return await _simple_movement("DEPOSIT", body, user)


@app.post("/transactions/withdraw")
async def withdraw(body: AmountRequest, user: dict = Depends(current_user)):
    return await _simple_movement("WITHDRAWAL", body, user)


@app.post("/transactions/transfer")
async def transfer(body: TransferRequest, user: dict = Depends(current_user)):
    if not body.destination_account_id and not body.destination_account_number:
        raise HTTPException(400, "destination_account_id or destination_account_number is required")
    fingerprint = hashlib.sha256(f"{user['user_id']}|{body.source_account_id}|{body.destination_account_id}|"
                                 f"{(body.destination_account_number or '').upper()}|{body.amount}".encode()).hexdigest()

    def lookup():
        with pool.connection() as conn:
            return conn.execute("SELECT user_id,fingerprint,response FROM requests WHERE request_id=%s", (body.requestId,)).fetchone()

    prior = await asyncio.to_thread(lookup)
    if prior:
        if prior[0] != user["user_id"] or prior[1] != fingerprint:
            raise HTTPException(409, "requestId was already used for a different transfer")
        log_event("transfer_idempotent_replay", request_id=body.requestId)
        return {**prior[2], "idempotent": True}

    result = await call_account("/internal/balance/transfer", {
        "request_id": body.requestId, "user_id": user["user_id"], "source_account_id": body.source_account_id,
        "destination_account_id": body.destination_account_id, "destination_account_number": body.destination_account_number,
        "amount": str(body.amount),
    })
    src, dst = result["source"], result["destination"]
    own_destination = dst["user_id"] == user["user_id"]
    response = {
        "status": "COMPLETED",
        "requestId": body.requestId,
        "amount": float(body.amount),
        "currency": "INR",
        "source_account": {"account_id": src["account_id"], "account_number": src["account_number"], "balance": src["balance"]},
        "destination_account": {"account_id": dst["account_id"], "account_number": mask_account(dst["account_number"]),
                                # never reveal another customer's balance
                                **({"balance": dst["balance"]} if own_destination else {})},
        "notification": "queued",
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    event = new_event("transfer.completed", request_id=body.requestId, amount=float(body.amount), currency="INR",
                      source={"account_id": src["account_id"], "account_masked": mask_account(src["account_number"]), "user_id": src["user_id"]},
                      destination={"account_id": dst["account_id"], "account_masked": mask_account(dst["account_number"]), "user_id": dst["user_id"]})
    description = body.description or "Fund transfer"

    def record():
        with pool.connection() as conn:
            with conn.transaction():
                _ledger_row(conn, request_id=body.requestId, account_id=src["account_id"], account_number=src["account_number"],
                            user_id=src["user_id"], txn_type="TRANSFER_OUT", amount=body.amount, balance_after=src["balance"],
                            counterparty=mask_account(dst["account_number"]), description=f"{description} to {mask_account(dst['account_number'])}")
                _ledger_row(conn, request_id=body.requestId, account_id=dst["account_id"], account_number=dst["account_number"],
                            user_id=dst["user_id"], txn_type="TRANSFER_IN", amount=body.amount, balance_after=dst["balance"],
                            counterparty=mask_account(src["account_number"]), description=f"{description} from {mask_account(src['account_number'])}")
                first = conn.execute("INSERT INTO requests(request_id,user_id,operation,fingerprint,response) VALUES (%s,%s,'TRANSFER',%s,%s) "
                                     "ON CONFLICT DO NOTHING RETURNING request_id",
                                     (body.requestId, user["user_id"], fingerprint, Jsonb(response))).fetchone()
                if first:  # a concurrent duplicate must not emit a second event
                    conn.execute("INSERT INTO outbox(event_id,routing_key,payload) VALUES (%s,'transfer.completed',%s) ON CONFLICT DO NOTHING",
                                 (event["event_id"], Jsonb(event)))

    await asyncio.to_thread(record)
    outbox_signal.set()  # wake the publisher; the response does not wait for it
    log_event("transfer_completed", request_id=body.requestId, amount=float(body.amount), event_id=event["event_id"])
    return {**response, "idempotent": False}


def _parse_day(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, f"'{name}' must be a date in YYYY-MM-DD format")


@app.get("/accounts/{account_id}/statement")
async def statement(account_id: int, user: dict = Depends(current_user),
                    from_: str | None = Query(None, alias="from"), to: str | None = Query(None),
                    limit: int = Query(200, ge=1, le=500)):
    start, end = _parse_day(from_, "from"), _parse_day(to, "to")
    if start and end and start > end:
        raise HTTPException(400, "'from' must be on or before 'to'")
    # Ownership check is delegated to the service that owns accounts (403/404 are passed through).
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{ACCOUNT_SERVICE_URL}/accounts/{account_id}", headers=forward_headers(user))
    except httpx.RequestError:
        raise HTTPException(503, "account-service is unavailable")
    if resp.status_code >= 400:
        raise downstream_error(resp)
    account = resp.json()

    def query():
        sql = ("SELECT txn_ref,txn_type,amount,balance_after,counterparty_account,description,created_at FROM transactions "
               "WHERE account_id=%s")
        params: list = [account_id]
        if start:
            sql += " AND created_at >= %s"
            params.append(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc))
        if end:
            sql += " AND created_at < %s"
            params.append(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
        sql += " ORDER BY created_at DESC, id DESC LIMIT %s"
        params.append(limit)
        with pool.connection() as conn:
            return conn.execute(sql, params).fetchall()

    rows = await asyncio.to_thread(query)
    items = []
    for r in rows:
        credit = r[1] in ("DEPOSIT", "TRANSFER_IN")
        items.append({"reference": r[0], "type": r[1], "direction": "CREDIT" if credit else "DEBIT",
                      "amount": float(r[2]), "signed_amount": float(r[2]) if credit else -float(r[2]),
                      "running_balance": float(r[3]), "counterparty": r[4], "description": r[5], "created_at": r[6]})
    return {
        "account_id": account_id,
        "account_number": account["account_number"],
        "currency": account.get("currency", "INR"),
        "from": start, "to": end,
        "current_balance": account["balance"],
        "count": len(items),
        "order": "newest_first",
        "transactions": items,
    }

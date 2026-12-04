"""account-service: open accounts, balances and the atomic balance ledger. Owns the `accounts` database.

Money-moving endpoints live under /internal and are only callable by transaction-service (internal token; the
gateway never routes /internal). Every balance operation is idempotent on its request_id.
"""
import logging
import os
import secrets
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Literal

import httpx
from fastapi import Depends, HTTPException, Query, Request
from psycopg import errors
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator

from core import (create_app, current_user, downstream_error, forward_headers, log_event, make_pool,
                  mask_account, require_internal)

CUSTOMER_SERVICE_URL = os.getenv("CUSTOMER_SERVICE_URL", "http://customer-service:8000")
pool = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id              SERIAL PRIMARY KEY,
    account_number  TEXT UNIQUE NOT NULL,
    user_id         TEXT NOT NULL,
    account_type    TEXT NOT NULL CHECK (account_type IN ('SAVINGS','CURRENT')),
    balance         NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (balance >= 0),
    currency        TEXT NOT NULL DEFAULT 'INR',
    status          TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id);
CREATE TABLE IF NOT EXISTS balance_operations (
    request_id  TEXT PRIMARY KEY,
    operation   TEXT NOT NULL,
    result      JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

Money = Field(gt=0, le=Decimal("1000000"), max_digits=12, decimal_places=2)


@asynccontextmanager
async def lifespan(_):
    global pool
    pool = make_pool()
    with pool.connection() as conn:
        conn.execute(SCHEMA)
    yield
    pool.close()


app = create_app("Aurora Account Service", lifespan)

COLS = "id,account_number,user_id,account_type,balance,currency,status,created_at"


def to_dict(row) -> dict:
    d = dict(zip(COLS.split(","), row))
    d["balance"] = float(d["balance"])
    d["type"] = d["account_type"]
    return d


class OpenAccountRequest(BaseModel):
    account_type: Literal["SAVINGS", "CURRENT"] | None = None
    type: Literal["SAVINGS", "CURRENT"] | None = None  # alias accepted for convenience

    @model_validator(mode="after")
    def pick(self):
        self.account_type = self.account_type or self.type or "SAVINGS"
        return self


class BalanceChange(BaseModel):
    request_id: str = Field(min_length=8, max_length=100)
    user_id: str
    account_id: int
    amount: Decimal = Money


class TransferRequest(BaseModel):
    request_id: str = Field(min_length=8, max_length=100)
    user_id: str
    source_account_id: int
    destination_account_id: int | None = None
    destination_account_number: str | None = None
    amount: Decimal = Money


@app.get("/health")
def health():
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "healthy", "service": "account-service", "database": "up"}
    except Exception:
        return {"status": "degraded", "service": "account-service", "database": "down"}


# ------------------------------------------------------------------ public (via gateway)
@app.post("/accounts", status_code=201)
def open_account(body: OpenAccountRequest, user: dict = Depends(current_user)):
    # Synchronous REST call with a timeout: a profile must exist before an account can be opened.
    try:
        resp = httpx.get(f"{CUSTOMER_SERVICE_URL}/customers/me", headers=forward_headers(user), timeout=5.0)
    except httpx.TimeoutException:
        raise HTTPException(504, "customer-service timed out while checking the profile")
    except httpx.RequestError:
        raise HTTPException(503, "customer-service is unavailable; try again shortly")
    if resp.status_code == 404:
        raise HTTPException(400, "Create your customer profile (POST /customers) before opening an account")
    if resp.status_code >= 400:
        raise downstream_error(resp)
    profile = resp.json()
    if profile.get("kyc_status") == "REJECTED":
        raise HTTPException(403, "KYC was rejected; accounts cannot be opened")
    with pool.connection() as conn:
        for _ in range(5):
            number = "AUR" + "".join(secrets.choice("0123456789") for _ in range(10))
            try:
                row = conn.execute(
                    f"INSERT INTO accounts(account_number,user_id,account_type) VALUES (%s,%s,%s) RETURNING {COLS}",
                    (number, user["user_id"], body.account_type),
                ).fetchone()
                break
            except errors.UniqueViolation:
                conn.rollback()
        else:
            raise HTTPException(500, "Could not allocate an account number")
    log_event("account_opened", user_id=user["user_id"], account_id=row[0], account_type=body.account_type)
    return to_dict(row)


@app.get("/accounts")
def list_accounts(user: dict = Depends(current_user), all: bool = Query(False, description="ADMIN only: list every account")):
    with pool.connection() as conn:
        if all and user["role"] == "ADMIN":
            rows = conn.execute(f"SELECT {COLS} FROM accounts ORDER BY id").fetchall()
        else:
            rows = conn.execute(f"SELECT {COLS} FROM accounts WHERE user_id=%s ORDER BY id", (user["user_id"],)).fetchall()
    accounts = [to_dict(r) for r in rows]
    return {"accounts": accounts, "total_balance": round(sum(a["balance"] for a in accounts), 2)}


@app.get("/accounts/{account_id}")
def get_account(account_id: int, user: dict = Depends(current_user)):
    with pool.connection() as conn:
        row = conn.execute(f"SELECT {COLS} FROM accounts WHERE id=%s", (account_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Account not found")
    if row[2] != user["user_id"] and user["role"] != "ADMIN":
        log_event("account_access_denied", level=logging.WARNING, user_id=user["user_id"], account_id=account_id)
        raise HTTPException(403, "You can only access your own accounts")
    return to_dict(row)


# ------------------------------------------------------------------ internal (transaction-service only)
def _stored(conn, request_id: str):
    row = conn.execute("SELECT result FROM balance_operations WHERE request_id=%s", (request_id,)).fetchone()
    if row:
        return {**row[0], "idempotent_replay": True}
    return None


def _run_idempotent(request_id: str, operation: str, fn):
    """Run fn(conn) in one DB transaction and record its result under request_id; replays return the stored result."""
    with pool.connection() as conn:
        prior = _stored(conn, request_id)
        if prior:
            return prior
        try:
            with conn.transaction():
                result = fn(conn)
                conn.execute("INSERT INTO balance_operations(request_id,operation,result) VALUES (%s,%s,%s)",
                             (request_id, operation, Jsonb(result)))
            return {**result, "idempotent_replay": False}
        except errors.UniqueViolation:
            # A concurrent duplicate committed first; return its result instead of applying twice.
            prior = _stored(conn, request_id)
            if prior:
                return prior
            raise


def _lock_owned(conn, account_id: int, user_id: str):
    row = conn.execute("SELECT id,account_number,user_id,balance FROM accounts WHERE id=%s FOR UPDATE", (account_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Account not found")
    if row[2] != user_id:
        raise HTTPException(403, "You can only use your own accounts")
    return row


@app.post("/internal/balance/deposit", dependencies=[Depends(require_internal)])
def internal_deposit(body: BalanceChange):
    def apply(conn):
        acc = _lock_owned(conn, body.account_id, body.user_id)
        new = conn.execute("UPDATE accounts SET balance=balance+%s WHERE id=%s RETURNING balance", (body.amount, acc[0])).fetchone()[0]
        return {"account_id": acc[0], "account_number": acc[1], "user_id": acc[2], "amount": float(body.amount), "balance": float(new)}
    return _run_idempotent(body.request_id, "DEPOSIT", apply)


@app.post("/internal/balance/withdraw", dependencies=[Depends(require_internal)])
def internal_withdraw(body: BalanceChange):
    def apply(conn):
        acc = _lock_owned(conn, body.account_id, body.user_id)
        if acc[3] < body.amount:
            raise HTTPException(400, f"Insufficient funds: available balance is INR {acc[3]:,.2f}, requested INR {body.amount:,.2f}")
        new = conn.execute("UPDATE accounts SET balance=balance-%s WHERE id=%s RETURNING balance", (body.amount, acc[0])).fetchone()[0]
        return {"account_id": acc[0], "account_number": acc[1], "user_id": acc[2], "amount": float(body.amount), "balance": float(new)}
    return _run_idempotent(body.request_id, "WITHDRAWAL", apply)


@app.post("/internal/balance/transfer", dependencies=[Depends(require_internal)])
def internal_transfer(body: TransferRequest):
    if not body.destination_account_id and not body.destination_account_number:
        raise HTTPException(400, "destination_account_id or destination_account_number is required")

    def apply(conn):
        if body.destination_account_number:
            dest = conn.execute("SELECT id FROM accounts WHERE account_number=%s", (body.destination_account_number.strip().upper(),)).fetchone()
            if not dest:
                raise HTTPException(404, "Destination account not found")
            dest_id = dest[0]
        else:
            dest_id = body.destination_account_id
        if dest_id == body.source_account_id:
            raise HTTPException(400, "Source and destination accounts must be different")
        # Lock both rows in a stable order to avoid deadlocks; both updates commit or neither does.
        rows = conn.execute("SELECT id,account_number,user_id,balance FROM accounts WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                            ([body.source_account_id, dest_id],)).fetchall()
        by_id = {r[0]: r for r in rows}
        src, dst = by_id.get(body.source_account_id), by_id.get(dest_id)
        if not src:
            raise HTTPException(404, "Source account not found")
        if not dst:
            raise HTTPException(404, "Destination account not found")
        if src[2] != body.user_id:
            raise HTTPException(403, "You can only transfer from your own accounts")
        if src[3] < body.amount:
            raise HTTPException(400, f"Insufficient funds: available balance is INR {src[3]:,.2f}, requested INR {body.amount:,.2f}")
        src_bal = conn.execute("UPDATE accounts SET balance=balance-%s WHERE id=%s RETURNING balance", (body.amount, src[0])).fetchone()[0]
        dst_bal = conn.execute("UPDATE accounts SET balance=balance+%s WHERE id=%s RETURNING balance", (body.amount, dst[0])).fetchone()[0]
        return {
            "amount": float(body.amount),
            "source": {"account_id": src[0], "account_number": src[1], "user_id": src[2], "balance": float(src_bal)},
            "destination": {"account_id": dst[0], "account_number": dst[1], "user_id": dst[2], "balance": float(dst_bal)},
        }

    result = _run_idempotent(body.request_id, "TRANSFER", apply)
    log_event("transfer_applied", request_id=body.request_id, replay=result["idempotent_replay"],
              source=mask_account(result["source"]["account_number"]), destination=mask_account(result["destination"]["account_number"]))
    return result

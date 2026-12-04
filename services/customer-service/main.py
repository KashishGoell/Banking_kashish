"""customer-service: customer profile and KYC status. Owns the `customers` database."""
import re
from contextlib import asynccontextmanager
from datetime import date
from typing import Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from core import create_app, current_user, log_event, make_pool, require_admin

pool = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    user_id         TEXT PRIMARY KEY,
    full_name       TEXT NOT NULL,
    email           TEXT NOT NULL DEFAULT '',
    phone           TEXT NOT NULL DEFAULT '',
    date_of_birth   DATE,
    address         TEXT NOT NULL DEFAULT '',
    id_type         TEXT NOT NULL DEFAULT '',
    id_last4        TEXT NOT NULL DEFAULT '',
    kyc_status      TEXT NOT NULL DEFAULT 'PENDING' CHECK (kyc_status IN ('PENDING','VERIFIED','REJECTED')),
    kyc_updated_at  TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

ID_RULES = {
    "AADHAAR": re.compile(r"^[2-9]\d{11}$"),
    "PAN": re.compile(r"^[A-Z]{5}\d{4}[A-Z]$"),
    "PASSPORT": re.compile(r"^[A-Z][0-9]{7}$"),
}


@asynccontextmanager
async def lifespan(_):
    global pool
    pool = make_pool()
    with pool.connection() as conn:
        conn.execute(SCHEMA)
    yield
    pool.close()


app = create_app("Aurora Customer Service", lifespan)


class ProfileRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(default="", max_length=20)
    date_of_birth: date | None = None
    address: str = Field(default="", max_length=300)
    id_type: Literal["AADHAAR", "PAN", "PASSPORT", ""] = ""
    id_number: str = Field(default="", max_length=20, description="Validated, then only the last 4 characters are stored")


class KycUpdate(BaseModel):
    kyc_status: Literal["PENDING", "VERIFIED", "REJECTED"]


COLUMNS = "user_id,full_name,email,phone,date_of_birth,address,id_type,id_last4,kyc_status,kyc_updated_at,created_at,updated_at"


def to_dict(row) -> dict:
    keys = COLUMNS.split(",")
    data = dict(zip(keys, row))
    data["id_number_masked"] = ("••••" + data.pop("id_last4")) if data.get("id_last4") else ""
    return data


@app.get("/health")
def health():
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "healthy", "service": "customer-service", "database": "up"}
    except Exception:
        return {"status": "degraded", "service": "customer-service", "database": "down"}


@app.post("/customers", status_code=201)
def upsert_profile(body: ProfileRequest, user: dict = Depends(current_user)):
    """Create or update the caller's own profile. A well-formed ID runs simulated e-KYC and marks the profile VERIFIED."""
    id_number = re.sub(r"[\s-]", "", body.id_number.upper())
    kyc = "PENDING"
    if body.id_type:
        if not ID_RULES[body.id_type].match(id_number):
            raise HTTPException(400, f"{body.id_type} number format is invalid")
        kyc = "VERIFIED"
    if body.date_of_birth and (date.today().year - body.date_of_birth.year) < 18:
        raise HTTPException(400, "Customer must be at least 18 years old")
    phone = re.sub(r"[^\d+]", "", body.phone)
    with pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO customers(user_id,full_name,email,phone,date_of_birth,address,id_type,id_last4,kyc_status,kyc_updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, CASE WHEN %s='VERIFIED' THEN now() END)
            ON CONFLICT (user_id) DO UPDATE SET
                full_name=EXCLUDED.full_name, phone=EXCLUDED.phone, date_of_birth=EXCLUDED.date_of_birth,
                address=EXCLUDED.address,
                id_type=CASE WHEN EXCLUDED.id_type<>'' THEN EXCLUDED.id_type ELSE customers.id_type END,
                id_last4=CASE WHEN EXCLUDED.id_type<>'' THEN EXCLUDED.id_last4 ELSE customers.id_last4 END,
                kyc_status=CASE WHEN EXCLUDED.id_type<>'' THEN EXCLUDED.kyc_status ELSE customers.kyc_status END,
                kyc_updated_at=CASE WHEN EXCLUDED.id_type<>'' THEN now() ELSE customers.kyc_updated_at END,
                updated_at=now()
            """,
            (user["user_id"], body.full_name.strip(), user["email"], phone, body.date_of_birth, body.address.strip(),
             body.id_type, id_number[-4:] if id_number else "", kyc, kyc),
        )
        row = conn.execute(f"SELECT {COLUMNS} FROM customers WHERE user_id=%s", (user["user_id"],)).fetchone()
    log_event("customer_profile_saved", user_id=user["user_id"], kyc_status=row[8])
    return to_dict(row)


@app.get("/customers/me")
def my_profile(user: dict = Depends(current_user)):
    with pool.connection() as conn:
        row = conn.execute(f"SELECT {COLUMNS} FROM customers WHERE user_id=%s", (user["user_id"],)).fetchone()
    if not row:
        raise HTTPException(404, "Customer profile not found. Create one with POST /customers")
    return to_dict(row)


@app.get("/customers")
def list_customers(_: dict = Depends(require_admin)):
    with pool.connection() as conn:
        rows = conn.execute(f"SELECT {COLUMNS} FROM customers ORDER BY created_at DESC LIMIT 500").fetchall()
    return {"customers": [to_dict(r) for r in rows]}


@app.patch("/customers/{user_id}/kyc")
def update_kyc(user_id: str, body: KycUpdate, admin: dict = Depends(require_admin)):
    with pool.connection() as conn:
        row = conn.execute(
            f"UPDATE customers SET kyc_status=%s, kyc_updated_at=now(), updated_at=now() WHERE user_id=%s RETURNING {COLUMNS}",
            (body.kyc_status, user_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Customer not found")
    log_event("kyc_updated", user_id=user_id, kyc_status=body.kyc_status, by=admin["user_id"])
    return to_dict(row)

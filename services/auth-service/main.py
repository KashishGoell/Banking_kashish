"""auth-service: registration, login, JWT issue/validation and roles (CUSTOMER, ADMIN). Owns the `auth` database."""
import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from core import JWT_ALGORITHM, JWT_ISSUER, JWT_SECRET, create_app, current_user, decode_token, log_event, make_pool
from events import EventBus, new_event

TOKEN_HOURS = int(os.getenv("JWT_EXPIRY_HOURS", "8"))
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
PBKDF2_ROUNDS = 210_000

pool = None
bus = EventBus()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    user_id       TEXT UNIQUE NOT NULL,
    email         TEXT UNIQUE NOT NULL,
    full_name     TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('CUSTOMER','ADMIN')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ
);
"""


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ROUNDS).hex()
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${digest}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        _, rounds, salt, digest = encoded.split("$")
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(rounds)).hex()
        return hmac.compare_digest(actual, digest)
    except Exception:
        return False


def seed_admin() -> None:
    email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("ADMIN_PASSWORD", "")
    if not email or not password:
        log_event("admin_seed_skipped", level=logging.WARNING, reason="ADMIN_EMAIL/ADMIN_PASSWORD not set")
        return
    with pool.connection() as conn:
        row = conn.execute("SELECT user_id FROM users WHERE email=%s", (email,)).fetchone()
        if row:
            conn.execute("UPDATE users SET role='ADMIN', password_hash=%s WHERE email=%s", (hash_password(password), email))
        else:
            conn.execute(
                "INSERT INTO users(user_id,email,full_name,password_hash,role) VALUES (%s,%s,%s,%s,'ADMIN')",
                ("ADM-" + secrets.token_hex(4).upper(), email, "Bank Administrator", hash_password(password)),
            )
    log_event("admin_seeded")


@asynccontextmanager
async def lifespan(_):
    global pool
    if len(JWT_SECRET) < 32:
        log_event("weak_jwt_secret", level=logging.WARNING, hint="JWT_SECRET should be at least 32 characters")
    pool = make_pool()
    with pool.connection() as conn:
        conn.execute(SCHEMA)
    seed_admin()
    yield
    await bus.close()
    pool.close()


app = create_app("Aurora Auth Service", lifespan)


class RegisterRequest(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(default="", max_length=120)


class LoginRequest(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=128)


@app.get("/health")
def health():
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        db = "up"
    except Exception:
        db = "down"
    return {"status": "healthy" if db == "up" else "degraded", "service": "auth-service", "database": db}


@app.post("/auth/register", status_code=201)
def register(body: RegisterRequest):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "A valid email address is required")
    if not re.search(r"[A-Za-z]", body.password) or not re.search(r"\d", body.password):
        raise HTTPException(400, "Password must contain letters and numbers")
    user_id = "USR-" + secrets.token_hex(5).upper()
    with pool.connection() as conn:
        exists = conn.execute("SELECT 1 FROM users WHERE email=%s", (email,)).fetchone()
        if exists:
            raise HTTPException(409, "An account with this email already exists")
        # Self-registration always creates a CUSTOMER; ADMIN accounts are provisioned from configuration.
        conn.execute(
            "INSERT INTO users(user_id,email,full_name,password_hash,role) VALUES (%s,%s,%s,%s,'CUSTOMER')",
            (user_id, email, body.full_name.strip(), hash_password(body.password)),
        )
    log_event("user_registered", user_id=user_id)
    return {"user_id": user_id, "email": email, "full_name": body.full_name.strip(), "role": "CUSTOMER"}


@app.post("/auth/login")
async def login(body: LoginRequest, request: Request):
    email = body.email.strip().lower()

    def _check():
        with pool.connection() as conn:
            row = conn.execute("SELECT user_id,password_hash,role,full_name FROM users WHERE email=%s", (email,)).fetchone()
            if not row or not verify_password(body.password, row[1]):
                return None
            conn.execute("UPDATE users SET last_login_at=now() WHERE user_id=%s", (row[0],))
            return row

    row = await asyncio.to_thread(_check)
    if not row:
        log_event("login_failed", level=logging.WARNING)
        raise HTTPException(401, "Invalid email or password")
    now = datetime.now(timezone.utc)
    exp = now + timedelta(hours=TOKEN_HOURS)
    token = jwt.encode(
        {"sub": row[0], "role": row[2], "email": email, "name": row[3], "iat": now, "exp": exp, "iss": JWT_ISSUER, "jti": secrets.token_hex(8)},
        JWT_SECRET, algorithm=JWT_ALGORITHM,
    )
    log_event("login_succeeded", user_id=row[0], role=row[2])
    # Login event is consumed by notification-service; publishing never blocks the login.
    asyncio.create_task(bus.publish_best_effort("user.login", new_event("user.login", user_id=row[0], source_ip=request.headers.get("x-forwarded-for", ""))))
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_at": exp.isoformat(),
        "user": {"user_id": row[0], "email": email, "role": row[2], "full_name": row[3]},
    }


@app.get("/auth/validate")
def validate(request: Request):
    """Called by the api-gateway for every protected request: signature, expiry, issuer and that the user still exists."""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    try:
        claims = decode_token(auth[7:].strip())
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token has expired")
    except jwt.PyJWTError:
        raise HTTPException(401, "Invalid token")
    with pool.connection() as conn:
        row = conn.execute("SELECT role FROM users WHERE user_id=%s", (claims["sub"],)).fetchone()
    if not row or row[0] != claims["role"]:
        raise HTTPException(401, "User no longer valid")
    return {"valid": True, "user_id": claims["sub"], "role": claims["role"], "exp": claims["exp"]}


@app.get("/auth/me")
def me(user: dict = Depends(current_user)):
    with pool.connection() as conn:
        row = conn.execute("SELECT user_id,email,full_name,role,created_at,last_login_at FROM users WHERE user_id=%s", (user["user_id"],)).fetchone()
    if not row:
        raise HTTPException(404, "User not found")
    return {"user_id": row[0], "email": row[1], "full_name": row[2], "role": row[3], "created_at": row[4], "last_login_at": row[5]}

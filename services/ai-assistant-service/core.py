"""Service plumbing: structured JSON logs, correlation IDs, uniform JSON errors and JWT checks.

Every microservice keeps its own copy of this file (services share no code and no database).
"""
import contextvars
import json
import logging
import os
import sys
import time
import uuid
from typing import Any, Callable

import jwt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

SERVICE_NAME = os.getenv("SERVICE_NAME", "service")
JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
JWT_ISSUER = "aurora-auth"
INTERNAL_TOKEN = os.getenv("INTERNAL_SERVICE_TOKEN", "")

correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")


# --------------------------------------------------------------------------- logging
class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "service": SERVICE_NAME,
            "correlation_id": correlation_id_var.get(),
            "event": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if extra:
            payload.update(extra)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _setup_logging() -> logging.Logger:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    for noisy in ("uvicorn.access", "httpx", "httpcore", "aiormq", "aio_pika", "azure", "openai", "pika"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger(SERVICE_NAME)


log = _setup_logging()


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> None:
    log.log(level, event, extra={"fields": fields})


# --------------------------------------------------------------------------- errors
def error_body(code: int, message: str, details: Any = None) -> dict:
    body: dict[str, Any] = {"error": {"code": code, "message": message, "correlation_id": correlation_id_var.get()}}
    if details is not None:
        body["error"]["details"] = details
    return body


def create_app(title: str, lifespan: Callable | None = None, version: str = "1.0.0") -> FastAPI:
    app = FastAPI(title=title, version=version, lifespan=lifespan)

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):
        cid = request.headers.get("x-correlation-id") or str(uuid.uuid4())
        token = correlation_id_var.set(cid)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:  # pragma: no cover - last-resort guard
            log.exception("unhandled_error")
            response = JSONResponse(status_code=500, content=error_body(500, "Internal server error"))
        duration = round((time.perf_counter() - start) * 1000, 1)
        response.headers["X-Correlation-ID"] = cid
        if request.url.path != "/health":
            log_event("http_request", method=request.method, path=request.url.path,
                      status=response.status_code, duration_ms=duration)
        correlation_id_var.reset(token)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException):
        headers = getattr(exc, "headers", None)
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.status_code, str(exc.detail)), headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        details = [{"field": ".".join(str(p) for p in e.get("loc", []) if p != "body"), "message": e.get("msg")} for e in exc.errors()]
        return JSONResponse(status_code=422, content=error_body(422, "Request validation failed", details))

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        log.exception("unhandled_error")
        return JSONResponse(status_code=500, content=error_body(500, "Internal server error"))

    return app


# --------------------------------------------------------------------------- auth
def decode_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM], issuer=JWT_ISSUER,
                      options={"require": ["exp", "sub", "role", "iss"]})


def current_user(request: Request) -> dict:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Missing bearer token")
    token = auth[7:].strip()
    try:
        claims = decode_token(token)
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token has expired")
    except jwt.PyJWTError:
        raise HTTPException(401, "Invalid token")
    return {"user_id": claims["sub"], "role": claims["role"], "email": claims.get("email", ""), "token": token}


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "ADMIN":
        raise HTTPException(403, "ADMIN role required")
    return user


def require_internal(request: Request) -> None:
    """Endpoints under /internal are only reachable service-to-service (the gateway blocks them too)."""
    if not INTERNAL_TOKEN or request.headers.get("x-internal-token") != INTERNAL_TOKEN:
        raise HTTPException(403, "Internal endpoint")


def forward_headers(user: dict | None = None, internal: bool = False) -> dict:
    headers = {"x-correlation-id": correlation_id_var.get()}
    if user and user.get("token"):
        headers["authorization"] = f"Bearer {user['token']}"
    if internal:
        headers["x-internal-token"] = INTERNAL_TOKEN
    return headers


def downstream_error(resp) -> HTTPException:
    """Translate a downstream JSON error into an HTTPException with the same status and message."""
    try:
        message = resp.json()["error"]["message"]
    except Exception:
        message = f"Downstream error ({resp.status_code})"
    return HTTPException(resp.status_code, message)


# --------------------------------------------------------------------------- database
def make_pool(dsn: str | None = None, max_size: int = 10):
    """Create a psycopg connection pool and wait (with retries) until the database accepts connections."""
    from psycopg_pool import ConnectionPool

    dsn = dsn or os.environ["DATABASE_URL"]
    pool = ConnectionPool(dsn, min_size=1, max_size=max_size, open=False, timeout=10)
    for attempt in range(1, 31):
        try:
            pool.open(wait=True, timeout=5)
            log_event("database_connected", attempt=attempt)
            return pool
        except Exception as exc:  # pragma: no cover - startup retry
            log_event("database_waiting", level=logging.WARNING, attempt=attempt, error=exc.__class__.__name__)
            time.sleep(2)
    raise RuntimeError("Database not reachable")


def mask_account(number: str | None) -> str:
    if not number:
        return ""
    return "••••" + str(number)[-4:]

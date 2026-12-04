"""api-gateway: the single entry point. Routing, JWT validation (delegated to auth-service), rate limiting,
timeouts, correlation IDs and uniform JSON errors. Owns no data store."""
import asyncio
import hashlib
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

import httpx
from fastapi import HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

from core import correlation_id_var, create_app, log_event

SERVICES = {
    "auth": os.getenv("AUTH_SERVICE_URL", "http://auth-service:8000"),
    "customer": os.getenv("CUSTOMER_SERVICE_URL", "http://customer-service:8000"),
    "account": os.getenv("ACCOUNT_SERVICE_URL", "http://account-service:8000"),
    "transaction": os.getenv("TRANSACTION_SERVICE_URL", "http://transaction-service:8000"),
    "notification": os.getenv("NOTIFICATION_SERVICE_URL", "http://notification-service:8000"),
    "document": os.getenv("DOCUMENT_SERVICE_URL", "http://document-service:8000"),
    "ai-assistant": os.getenv("AI_SERVICE_URL", "http://ai-assistant-service:8000"),
}
# Order matters: the statement endpoint lives in transaction-service even though it sits under /accounts.
ROUTES = [
    (re.compile(r"^/accounts/\d+/statement/?$"), "transaction"),
    (re.compile(r"^/auth(/|$)"), "auth"),
    (re.compile(r"^/customers(/|$)"), "customer"),
    (re.compile(r"^/accounts(/|$)"), "account"),
    (re.compile(r"^/transactions(/|$)"), "transaction"),
    (re.compile(r"^/notifications(/|$)"), "notification"),
    (re.compile(r"^/documents(/|$)"), "document"),
    (re.compile(r"^/ai(/|$)"), "ai-assistant"),
]
PUBLIC = {("POST", "/auth/register"), ("POST", "/auth/login")}
TIMEOUTS = {"ai-assistant": 120.0, "document": 60.0}
RATE_LIMIT = int(os.getenv("GATEWAY_RATE_LIMIT_PER_MINUTE", "300"))
LOGIN_RATE_LIMIT = int(os.getenv("LOGIN_RATE_LIMIT_PER_MINUTE", "20"))
TOKEN_CACHE_SECONDS = 30

client: httpx.AsyncClient | None = None
_token_cache: dict[str, tuple[dict, float]] = {}
_windows: dict[str, deque] = defaultdict(deque)


@asynccontextmanager
async def lifespan(_):
    global client
    client = httpx.AsyncClient(timeout=15.0)
    yield
    await client.aclose()


app = create_app("Aurora API Gateway", lifespan)
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:3000").split(","),
                   allow_methods=["*"], allow_headers=["*"], expose_headers=["X-Correlation-ID", "Retry-After"])


def rate_limit(key: str, limit: int) -> None:
    now = time.monotonic()
    window = _windows[key]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= limit:
        retry = int(60 - (now - window[0])) + 1
        log_event("rate_limited", level=logging.WARNING, key=key.split(":")[0], limit=limit)
        raise HTTPException(429, f"Rate limit exceeded ({limit} requests/minute). Retry in {retry}s", headers={"Retry-After": str(retry)})
    window.append(now)


async def validate_token(auth_header: str) -> dict:
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(401, "Authentication required: send 'Authorization: Bearer <token>'")
    key = hashlib.sha256(auth_header.encode()).hexdigest()
    cached = _token_cache.get(key)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    try:
        resp = await client.get(f"{SERVICES['auth']}/auth/validate", timeout=5.0,
                                headers={"authorization": auth_header, "x-correlation-id": correlation_id_var.get()})
    except httpx.RequestError:
        raise HTTPException(503, "auth-service unavailable; cannot validate token")
    if resp.status_code != 200:
        raise HTTPException(401, resp.json().get("error", {}).get("message", "Invalid token"))
    claims = resp.json()
    if len(_token_cache) > 5000:
        _token_cache.clear()
    _token_cache[key] = (claims, time.monotonic() + TOKEN_CACHE_SECONDS)
    return claims


def resolve(path: str) -> str | None:
    for pattern, service in ROUTES:
        if pattern.search(path):
            return service
    return None


@app.get("/health")
def health():
    return {"status": "healthy", "service": "api-gateway"}


@app.get("/health/services")
async def health_services():
    async def probe(name: str, base: str):
        start = time.perf_counter()
        try:
            r = await client.get(f"{base}/health", timeout=3.0)
            body = r.json()
            return name, {**body, "latency_ms": round((time.perf_counter() - start) * 1000, 1)}
        except Exception as exc:
            return name, {"status": "down", "error": exc.__class__.__name__}

    results = dict(await asyncio.gather(*(probe(n, u) for n, u in SERVICES.items())))
    results["api-gateway"] = {"status": "healthy"}
    overall = "healthy" if all(v.get("status") == "healthy" for v in results.values()) else "degraded"
    return {"status": overall, "services": results}


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(full_path: str, request: Request):
    path = "/" + full_path
    method = request.method
    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown").split(",")[0].strip()

    if path.startswith("/internal") or "/internal/" in path:
        raise HTTPException(404, "Route not found")
    service = resolve(path)
    if not service:
        raise HTTPException(404, "Route not found")

    if (method, path.rstrip("/")) in PUBLIC:
        rate_limit(f"ip:{client_ip}:auth", LOGIN_RATE_LIMIT)
        claims = None
    else:
        claims = await validate_token(request.headers.get("authorization", ""))
        rate_limit(f"user:{claims['user_id']}", RATE_LIMIT)

    headers = {"x-correlation-id": correlation_id_var.get(), "x-forwarded-for": client_ip}
    for name in ("authorization", "content-type", "accept"):
        if request.headers.get(name):
            headers[name] = request.headers[name]
    body = await request.body()
    try:
        upstream = await client.request(method, SERVICES[service] + path, params=request.query_params, content=body,
                                        headers=headers, timeout=TIMEOUTS.get(service, 15.0))
    except httpx.TimeoutException:
        log_event("downstream_timeout", level=logging.ERROR, service=service, path=path)
        raise HTTPException(504, f"{service} service timed out")
    except httpx.RequestError as exc:
        log_event("downstream_unavailable", level=logging.ERROR, service=service, error=exc.__class__.__name__)
        raise HTTPException(503, f"{service} service is unavailable")

    log_event("routed", service=service, path=path, status=upstream.status_code, user_id=claims["user_id"] if claims else None)
    passthrough = {k: v for k, v in upstream.headers.items() if k.lower() in ("content-disposition", "retry-after")}
    return Response(content=upstream.content, status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type", "application/json"), headers=passthrough)

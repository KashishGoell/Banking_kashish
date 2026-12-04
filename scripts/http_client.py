"""Tiny stdlib-only HTTP client shared by seed_documents.py and smoke_test.py (no pip install needed)."""
import json
import os
import time
import urllib.error
import urllib.request
import uuid

BASE = os.getenv("GATEWAY_URL", "http://localhost:8080").rstrip("/")


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def request(method, path, token=None, body=None, files=None, timeout=120, raw=False):
    headers = {"X-Correlation-ID": f"script-{uuid.uuid4().hex[:12]}"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if files:
        boundary = uuid.uuid4().hex
        parts = []
        for field, (filename, content, ctype) in files.items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
                         f"Content-Type: {ctype}\r\n\r\n".encode() + content + b"\r\n")
        data = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            return payload if raw else (json.loads(payload) if payload else {})
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode(errors="replace")
        try:
            payload = json.loads(payload)
        except ValueError:
            pass
        raise ApiError(exc.code, payload) from None


def wait_for_gateway(seconds=180):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if request("GET", "/health", timeout=5).get("status") == "healthy":
                return True
        except Exception:
            pass
        time.sleep(3)
    raise SystemExit(f"Gateway {BASE} not healthy after {seconds}s")


def login(email, password):
    return request("POST", "/auth/login", body={"email": email, "password": password})["access_token"]

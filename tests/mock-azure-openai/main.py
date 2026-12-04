"""TEST DOUBLE ONLY - a minimal stand-in for the Azure OpenAI REST API used by tests/docker-compose.test.yml so the
pipeline can be exercised in CI without cloud credentials. It is never part of the graded deployment, which uses the
real Azure OpenAI service. Behaviour is deterministic:
  * embeddings: hashed bag-of-words vectors (1536 dims, L2-normalised)
  * chat: answers by quoting the first retrieved context chunk; drives the tool-calling loop; acts as a judge for E5
"""
import hashlib
import json
import math
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="mock-azure-openai (tests only)")
DIM = 1536
STOP = set("a an the of to for in on at is are was were be by and or i my me you your it this that what how do does can with from as about".split())


def embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]
    for w in words + [a + "_" + b for a, b in zip(words, words[1:])]:
        h = int(hashlib.md5(w.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0 if "_" not in w else 0.5
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def toks(text: str) -> int:
    return max(1, len(text) // 4)


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.post("/openai/deployments/{deployment}/embeddings")
async def embeddings(deployment: str, request: Request):
    body = await request.json()
    inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
    used = sum(toks(t) for t in inputs)
    return {"object": "list", "model": deployment, "usage": {"prompt_tokens": used, "total_tokens": used},
            "data": [{"object": "embedding", "index": i, "embedding": embed(t)} for i, t in enumerate(inputs)]}


def completion(deployment: str, message: dict, prompt_text: str, finish: str = "stop"):
    content = message.get("content") or ""
    p, c = toks(prompt_text), toks(content + json.dumps(message.get("tool_calls", "")))
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:10], "object": "chat.completion", "created": int(time.time()), "model": deployment,
            "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", **message}}],
            "usage": {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}}


def tool_call(name: str, args: dict) -> dict:
    return {"content": None, "tool_calls": [{"id": "call_" + uuid.uuid4().hex[:8], "type": "function",
                                             "function": {"name": name, "arguments": json.dumps(args)}}]}


@app.post("/openai/deployments/{deployment}/chat/completions")
async def chat(deployment: str, request: Request):
    body = await request.json()
    msgs = body["messages"]
    prompt_text = json.dumps(msgs)
    system = msgs[0].get("content") or ""
    last_user = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
    if "trigger-content-filter" in last_user:
        return JSONResponse(status_code=400, content={"error": {"code": "content_filter", "message": "The response was filtered",
                                                                "innererror": {"code": "ResponsibleAIPolicyViolation"}}})
    if body.get("tools"):
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        if not tool_msgs:
            m = re.search(r"account(?:_id| id)?\s*(\d+)", last_user)
            if m:
                return completion(deployment, tool_call("get_recent_transactions", {"account_id": int(m.group(1)), "limit": 3}), prompt_text, "tool_calls")
            return completion(deployment, tool_call("list_my_accounts", {}), prompt_text, "tool_calls")
        result = json.loads(tool_msgs[-1]["content"])
        if "accounts" in result and len(tool_msgs) == 1:
            if not result["accounts"]:
                return completion(deployment, {"content": "You don't have any accounts yet."}, prompt_text)
            return completion(deployment, tool_call("get_recent_transactions", {"account_id": result["accounts"][0]["account_id"], "limit": 3}), prompt_text, "tool_calls")
        if "error" in result:
            return completion(deployment, {"content": result["error"]}, prompt_text)
        lines = [f"- {t['date']}: {t['type'].replace('_', ' ').lower()} of INR {t['amount_inr']:,.2f}; balance afterwards INR {t['balance_after_inr']:,.2f}."
                 for t in result.get("transactions", [])]
        text = f"Here are your recent transactions on account {result.get('account', '')}:\n" + "\n".join(lines)
        return completion(deployment, {"content": text}, prompt_text)
    if "fact-checker" in system:
        return completion(deployment, {"content": json.dumps({"statements": 2, "unsupported": 0, "unsupported_examples": []})}, prompt_text)
    if "CONTEXT" in last_user or "Context:" in last_user:
        m = re.search(r"\[document: ([^|\]]+) \| page: (\d+)[^\]]*\]\n(.+?)(?:\n\n---|\Z)", last_user, re.DOTALL)
        if not m:
            return completion(deployment, {"content": json.dumps({"answer": "I could not find this in the bank's documents.", "sources": [], "confidence": 0})}, prompt_text)
        sentences = re.split(r"(?<=[.!?])\s+", m.group(3).strip())
        answer = " ".join(sentences[:3])[:600]
        payload = {"answer": answer, "sources": [{"document": m.group(1).strip(), "page": int(m.group(2))}], "confidence": 0.82}
        return completion(deployment, {"content": json.dumps(payload)}, prompt_text)
    return completion(deployment, {"content": "Aurora Bank offers savings accounts with competitive rates and a minimum balance of INR 10,000."}, prompt_text)

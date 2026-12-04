"""Azure OpenAI client wrapper (chat completions + embeddings).

* Endpoint, key, API version and deployment names come from environment variables.
* Retries with exponential back-off + jitter on 429 (honouring Retry-After), timeouts, connection errors and 5xx.
* Content-filter results (prompt rejected with 400 `content_filter`, or completion finish_reason `content_filter`)
  raise LLMContentFiltered so callers can answer gracefully.
* Every call logs prompt / completion / total tokens read from the API `usage` field.
"""
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import openai
from openai import AzureOpenAI

from core import log_event


class LLMError(Exception):
    status_code = 502
    outcome = "MODEL_ERROR"


class LLMNotConfigured(LLMError):
    status_code = 503
    outcome = "MODEL_NOT_CONFIGURED"


class LLMRateLimited(LLMError):
    status_code = 429
    outcome = "MODEL_RATE_LIMITED"


class LLMUnavailable(LLMError):
    status_code = 504
    outcome = "MODEL_TIMEOUT"


class LLMContentFiltered(LLMError):
    status_code = 200
    outcome = "BLOCKED_CONTENT_FILTER"

    def __init__(self, stage: str, categories: Any = None):
        super().__init__(f"Azure OpenAI content filter triggered on {stage}")
        self.stage = stage
        self.categories = categories


@dataclass
class ChatResult:
    content: str
    tool_calls: list = field(default_factory=list)
    finish_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    attempts: int = 1
    raw_message: Any = None


@dataclass
class EmbeddingResult:
    vectors: list[list[float]]
    tokens: int
    latency_ms: float


def _is_content_filter(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    body = getattr(exc, "body", None)
    text = str(exc)
    if code == "content_filter" or "content_filter" in text or "ResponsibleAIPolicyViolation" in text:
        return True
    if isinstance(body, dict):
        inner = body.get("innererror") or {}
        return body.get("code") == "content_filter" or inner.get("code") == "ResponsibleAIPolicyViolation"
    return False


def _filter_categories(exc: Exception):
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        return (body.get("innererror") or {}).get("content_filter_result")
    return None


class AzureLLM:
    def __init__(self, settings, client: Any = None, sleep: Callable[[float], None] = time.sleep):
        self.settings = settings
        self._client = client
        self._sleep = sleep

    @property
    def client(self):
        if self._client is None:
            if not self.settings.azure_configured:
                raise LLMNotConfigured("Azure OpenAI is not configured (set AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY)")
            self._client = AzureOpenAI(
                azure_endpoint=self.settings.azure_openai_endpoint,
                api_key=self.settings.azure_openai_api_key,
                api_version=self.settings.azure_openai_api_version,
                timeout=self.settings.llm_timeout_seconds,
                max_retries=0,  # retries are handled here so they can be logged and tested
            )
        return self._client

    def _backoff(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return min(retry_after, 30.0)
        return min(2 ** (attempt - 1), 16) + random.uniform(0, 0.5)

    def _with_retry(self, operation: str, fn: Callable[[], Any]):
        max_attempts = self.settings.llm_max_retries + 1
        for attempt in range(1, max_attempts + 1):
            try:
                return fn(), attempt
            except openai.RateLimitError as exc:
                retry_after = None
                try:
                    headers = exc.response.headers
                    if headers.get("retry-after-ms"):
                        retry_after = float(headers["retry-after-ms"]) / 1000
                    elif headers.get("retry-after"):
                        retry_after = float(headers["retry-after"])
                except Exception:
                    pass
                if attempt == max_attempts:
                    log_event("llm_rate_limited", level=logging.ERROR, operation=operation, attempts=attempt)
                    raise LLMRateLimited("Azure OpenAI rate limit reached; please retry shortly") from exc
                wait = self._backoff(attempt, retry_after)
                log_event("llm_retry", level=logging.WARNING, operation=operation, reason="429", attempt=attempt, wait_s=round(wait, 2))
                self._sleep(wait)
            except (openai.APITimeoutError, openai.APIConnectionError) as exc:
                if attempt == max_attempts:
                    log_event("llm_timeout", level=logging.ERROR, operation=operation, attempts=attempt)
                    raise LLMUnavailable("Azure OpenAI did not respond in time; please retry") from exc
                wait = self._backoff(attempt)
                log_event("llm_retry", level=logging.WARNING, operation=operation, reason=exc.__class__.__name__, attempt=attempt, wait_s=round(wait, 2))
                self._sleep(wait)
            except openai.InternalServerError as exc:
                if attempt == max_attempts:
                    raise LLMUnavailable("Azure OpenAI returned a server error") from exc
                wait = self._backoff(attempt)
                log_event("llm_retry", level=logging.WARNING, operation=operation, reason="5xx", attempt=attempt, wait_s=round(wait, 2))
                self._sleep(wait)
            except openai.BadRequestError as exc:
                if _is_content_filter(exc):
                    log_event("llm_content_filtered", level=logging.WARNING, operation=operation, stage="prompt")
                    raise LLMContentFiltered("prompt", _filter_categories(exc)) from exc
                raise LLMError(f"Azure OpenAI rejected the request: {getattr(exc, 'message', str(exc))[:200]}") from exc
            except openai.AuthenticationError as exc:
                raise LLMNotConfigured("Azure OpenAI authentication failed; check AZURE_OPENAI_API_KEY") from exc
            except openai.NotFoundError as exc:
                raise LLMNotConfigured("Azure OpenAI deployment not found; check the deployment names and API version") from exc

    def chat(self, messages: list[dict], *, temperature: float, top_p: float, max_tokens: int,
             response_format: dict | None = None, tools: list | None = None, tool_choice: Any = None,
             purpose: str = "chat") -> ChatResult:
        kwargs: dict[str, Any] = dict(model=self.settings.azure_openai_chat_deployment, messages=messages,
                                      temperature=temperature, top_p=top_p, max_tokens=max_tokens)
        if response_format:
            kwargs["response_format"] = response_format
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"
        start = time.perf_counter()
        response, attempts = None, 0
        for _ in range(3):  # adapt once per unsupported parameter (newer reasoning models: GPT-5 / o-series)
            try:
                response, attempts = self._with_retry(purpose, lambda: self.client.chat.completions.create(**kwargs))
                break
            except LLMError as exc:
                msg = str(exc)
                if "max_tokens" in msg and "max_tokens" in kwargs:
                    kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
                elif ("temperature" in msg or "top_p" in msg) and ("temperature" in kwargs or "top_p" in kwargs):
                    kwargs.pop("temperature", None)
                    kwargs.pop("top_p", None)
                else:
                    raise
                log_event("llm_parameter_adapted", level=logging.WARNING, deployment=self.settings.azure_openai_chat_deployment, reason=msg[:120])
        if response is None:
            raise LLMError("Azure OpenAI rejected the request parameters")
        latency = round((time.perf_counter() - start) * 1000, 1)
        choice = response.choices[0]
        usage = response.usage
        result = ChatResult(
            content=choice.message.content or "",
            tool_calls=list(choice.message.tool_calls or []),
            finish_reason=choice.finish_reason or "",
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            total_tokens=getattr(usage, "total_tokens", 0) or 0,
            latency_ms=latency,
            attempts=attempts,
            raw_message=choice.message,
        )
        log_event("llm_call", purpose=purpose, deployment=self.settings.azure_openai_chat_deployment,
                  prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                  total_tokens=result.total_tokens, latency_ms=latency, attempts=attempts,
                  finish_reason=result.finish_reason, temperature=temperature, top_p=top_p, max_tokens=max_tokens)
        if result.finish_reason == "content_filter":
            raise LLMContentFiltered("completion")
        return result

    def embed(self, texts: list[str], purpose: str = "embedding") -> EmbeddingResult:
        start = time.perf_counter()
        response, attempts = self._with_retry(purpose, lambda: self.client.embeddings.create(
            model=self.settings.azure_openai_embedding_deployment, input=texts))
        latency = round((time.perf_counter() - start) * 1000, 1)
        tokens = getattr(response.usage, "total_tokens", 0) or getattr(response.usage, "prompt_tokens", 0) or 0
        vectors = [d.embedding for d in sorted(response.data, key=lambda d: d.index)]
        log_event("embedding_call", purpose=purpose, deployment=self.settings.azure_openai_embedding_deployment,
                  inputs=len(texts), tokens=tokens, latency_ms=latency, attempts=attempts)
        return EmbeddingResult(vectors=vectors, tokens=tokens, latency_ms=latency)

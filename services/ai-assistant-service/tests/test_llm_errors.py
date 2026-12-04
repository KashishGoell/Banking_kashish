"""Error handling against the Azure OpenAI API: 429 with back-off, timeouts, content filter."""
from types import SimpleNamespace

import httpx
import openai
import pytest

from config import Settings
from llm import AzureLLM, LLMContentFiltered, LLMRateLimited, LLMUnavailable

REQ = httpx.Request("POST", "https://example.openai.azure.com/openai/deployments/x/chat/completions")


def ok_response(content="hi", finish="stop"):
    msg = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=finish)],
                           usage=SimpleNamespace(prompt_tokens=11, completion_tokens=5, total_tokens=16))


class FakeCompletions:
    def __init__(self, effects):
        self.effects = list(effects)
        self.calls = 0

    def create(self, **_):
        self.calls += 1
        effect = self.effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect


def make(effects, retries=3):
    completions = FakeCompletions(effects)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    sleeps = []
    llm = AzureLLM(Settings(llm_max_retries=retries, azure_openai_endpoint="https://x", azure_openai_api_key="k"), client=client, sleep=sleeps.append)
    return llm, completions, sleeps


def rate_limit(retry_after="2"):
    return openai.RateLimitError("Too many requests", response=httpx.Response(429, request=REQ, headers={"retry-after": retry_after}), body=None)


def call(llm):
    return llm.chat([{"role": "user", "content": "q"}], temperature=0, top_p=1, max_tokens=10)


def test_429_is_retried_with_retry_after_then_succeeds():
    llm, comp, sleeps = make([rate_limit("2"), rate_limit("1"), ok_response("done")])
    result = call(llm)
    assert result.content == "done" and result.attempts == 3 and comp.calls == 3
    assert sleeps == [2.0, 1.0]
    assert result.total_tokens == 16


def test_429_gives_up_after_max_retries():
    llm, comp, _ = make([rate_limit("0")] * 4, retries=3)
    with pytest.raises(LLMRateLimited):
        call(llm)
    assert comp.calls == 4


def test_timeout_retried_with_exponential_backoff_then_fails():
    llm, comp, sleeps = make([openai.APITimeoutError(request=REQ)] * 3, retries=2)
    with pytest.raises(LLMUnavailable):
        call(llm)
    assert comp.calls == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0]


def test_prompt_content_filter_is_not_retried():
    body = {"code": "content_filter", "message": "filtered", "innererror": {"code": "ResponsibleAIPolicyViolation", "content_filter_result": {"violence": {"filtered": True}}}}
    err = openai.BadRequestError("filtered", response=httpx.Response(400, request=REQ), body=body)
    llm, comp, _ = make([err])
    with pytest.raises(LLMContentFiltered) as exc:
        call(llm)
    assert comp.calls == 1 and exc.value.stage == "prompt" and exc.value.categories == {"violence": {"filtered": True}}


def test_completion_content_filter_finish_reason():
    llm, _, _ = make([ok_response("", finish="content_filter")])
    with pytest.raises(LLMContentFiltered) as exc:
        call(llm)
    assert exc.value.stage == "completion"


def test_server_error_retried():
    llm, comp, _ = make([openai.InternalServerError("boom", response=httpx.Response(500, request=REQ), body=None), ok_response("ok")])
    assert call(llm).content == "ok" and comp.calls == 2

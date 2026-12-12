"""Unit tests for the OpenRouter provider. No network: OpenRouter is faked."""
import json

import httpx
import pytest

from llm import LLM, OpenRouter

ANSWER = {
    "choices": [{"finish_reason": "stop", "message": {"content": "HubSpot is a good pick."}}],
    "usage": {"prompt_tokens": 36, "completion_tokens": 306},
}


def provider(handler, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)
    return OpenRouter(transport=httpx.MockTransport(handler))


async def test_returns_answer_and_token_counts(monkeypatch):
    llm = provider(lambda request: httpx.Response(200, json=ANSWER), monkeypatch)
    result = await llm.ask_generic_question("Be brief.", "Best CRM?", 0.7)
    assert result == LLM.SimpleResponse(answer="HubSpot is a good pick.", input_tokens=36, output_tokens=306)


async def test_request_shape(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=ANSWER)

    await provider(handler, monkeypatch).ask_generic_question("Be brief.", "Best CRM?", 0.7)
    request = seen[0]
    assert request.url == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"
    assert json.loads(request.content) == {
        "model": "anthropic/claude-haiku-4.5",
        "messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Best CRM?"}],
        "temperature": 0.7,
        "max_tokens": 1024,
    }


async def test_http_error_raises(monkeypatch):
    llm = provider(lambda request: httpx.Response(429, json={"error": {"code": 429}}), monkeypatch)
    with pytest.raises(httpx.HTTPStatusError):
        await llm.ask_generic_question("Be brief.", "Best CRM?", 0.7)


def test_parallelism(monkeypatch):
    llm = provider(lambda request: httpx.Response(200, json=ANSWER), monkeypatch)
    assert llm.parallelism() == 64
    monkeypatch.setenv("OPENROUTER_PARALLELISM", "16")
    assert llm.parallelism() == 16

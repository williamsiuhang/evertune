"""Unit tests for the LLM service. The provider is replaced with a fake."""
import httpx
import pytest
from fastapi.testclient import TestClient

from llm import LLM
from service import app as service


class FakeLLM:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    async def ask_generic_question(self, system_prompt, question, temperature):
        self.calls.append((system_prompt, question, temperature))
        if self.error:
            raise self.error
        return LLM.SimpleResponse(answer="HubSpot.", input_tokens=36, output_tokens=5)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(service, "llm", fake)
    return fake


client = TestClient(service.app)


def test_models_lists_the_configured_model():
    assert [m["id"] for m in client.get("/v1/models").json()["data"]] == [service.MODEL]


def test_chat_sends_the_system_prompt_and_last_user_message(fake):
    response = client.post("/v1/chat/completions", json={"model": "x", "stream": True, "temperature": 0.7, "messages": [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "Best CRM?"},
    ]})
    assert response.status_code == 200
    assert fake.calls == [("Be brief.", "Best CRM?", 0.7)]
    body = response.json()
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "HubSpot."}
    assert body["usage"] == {"prompt_tokens": 36, "completion_tokens": 5, "total_tokens": 41}


def test_chat_without_a_user_message_is_rejected(fake):
    response = client.post("/v1/chat/completions", json={"messages": [{"role": "system", "content": "Be brief."}]})
    assert response.status_code == 400 and fake.calls == []


def test_provider_failure_becomes_502(fake):
    fake.error = httpx.ReadTimeout("slow")
    response = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Best CRM?"}]})
    assert response.status_code == 502

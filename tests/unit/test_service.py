"""Unit tests for the LLM service. The provider is replaced with a fake."""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from llm import LLM
from service import app as service


PARALLELISM = 64


class FakeLLM:
    def __init__(self, error=None):
        self.calls, self.error = [], error
        self.delay, self.in_flight, self.peak = 0, 0, 0

    async def ask_generic_question(self, system_prompt, question, temperature):
        self.calls.append((system_prompt, question, temperature))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(self.delay)
        self.in_flight -= 1
        if self.error:
            raise self.error
        return LLM.SimpleResponse(answer="HubSpot.", input_tokens=36, output_tokens=5)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(service, "llm", fake)
    # Fresh limits per test: a semaphore that has been waited on belongs to one event loop.
    monkeypatch.setattr(service, "slots", asyncio.Semaphore(PARALLELISM))
    monkeypatch.setattr(service, "batch_slots", asyncio.Semaphore(PARALLELISM - service.CHAT_RESERVED))
    monkeypatch.setattr(service, "pending", 0)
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


# --- batch -----------------------------------------------------------------

def finished(client, batch_id):
    for _ in range(200):
        batch = client.get(f"/v1/batches/{batch_id}").json()
        if batch["status"] == "done":
            return batch
        time.sleep(0.01)
    raise AssertionError("batch did not finish")


def test_batch_asks_every_prompt_the_requested_number_of_times(fake):
    with TestClient(service.app) as live:   # one event loop, so the background batch keeps running
        created = live.post("/v1/batches", json={"prompts": ["Best CRM?", "Best VPN?"], "samples": 3,
                                                 "system_prompt": "Be brief.", "temperature": 0.7})
        assert created.status_code == 202 and created.json()["total"] == 6
        batch = finished(live, created.json()["id"])
    assert (batch["completed"], batch["failed"]) == (6, 0)
    assert sorted(fake.calls) == sorted([("Be brief.", "Best CRM?", 0.7)] * 3 + [("Be brief.", "Best VPN?", 0.7)] * 3)
    assert batch["results"][0]["answer"] == "HubSpot." and batch["results"][0]["output_tokens"] == 5


def test_a_failed_request_does_not_stop_the_batch(fake):
    fake.error = httpx.ReadTimeout("slow")
    with TestClient(service.app) as live:
        batch = finished(live, live.post("/v1/batches", json={"prompts": ["a", "b"]}).json()["id"])
    assert (batch["completed"], batch["failed"]) == (0, 2)
    assert batch["results"][0]["error"] == "ReadTimeout"


def test_batch_leaves_slots_free_for_chat(fake):
    fake.delay = 0.01
    with TestClient(service.app) as live:
        finished(live, live.post("/v1/batches", json={"prompts": ["q"], "samples": 200}).json()["id"])
    assert fake.peak == PARALLELISM - service.CHAT_RESERVED


def test_empty_batch_is_rejected(fake):
    assert client.post("/v1/batches", json={"prompts": []}).status_code == 400


def test_batch_is_refused_when_too_much_is_queued(fake, monkeypatch):
    monkeypatch.setattr(service, "MAX_PENDING", 5)
    assert client.post("/v1/batches", json={"prompts": ["q"], "samples": 6}).status_code == 429


def test_unknown_batch_is_404():
    assert client.get("/v1/batches/nope").status_code == 404

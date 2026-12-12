"""The service, the real OpenRouter provider class and the fake provider together. No network."""
import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from llm import OpenRouter
from loadtest import fake_provider
from service import app as service

CHAT = {"messages": [{"role": "user", "content": "Best CRM?"}]}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://fake-provider/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(service, "llm", OpenRouter(transport=httpx.ASGITransport(app=fake_provider.app)))
    monkeypatch.setattr(service, "slots", asyncio.Semaphore(64))
    monkeypatch.setattr(service, "batch_slots", asyncio.Semaphore(56))
    monkeypatch.setattr(service, "pending", 0)
    monkeypatch.setattr(service, "RETRY_BACKOFF_S", 0)
    fake_provider.reset_faults()
    fake_provider.faults.update(latency_s=0, retry_after_s=0)
    with TestClient(service.app) as client:
        yield client


def test_chat_answers_through_the_real_provider_class(client):
    response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 200 and response.json()["usage"]["completion_tokens"] == 306


def test_two_429s_then_an_answer(client, monkeypatch):
    rolls = iter([0.0, 0.0, 0.99])
    monkeypatch.setattr(fake_provider.random, "random", lambda: next(rolls))
    fake_provider.faults["rate_429"] = 0.5
    assert client.post("/v1/chat/completions", json=CHAT).status_code == 200
    assert fake_provider.served == {"429": 2, "200": 1}


def test_a_provider_that_always_fails_gives_502_after_three_attempts(client):
    fake_provider.faults["rate_500"] = 1
    response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 502 and response.json()["detail"] == "provider error: http_500"
    assert fake_provider.served == {"500": 3}


def test_a_batch_against_a_flaky_provider_completes_most_requests(client):
    fake_provider.faults.update(rate_429=0.2, rate_500=0.1)
    batch_id = client.post("/v1/batches", json={"prompts": ["a", "b"], "samples": 100}).json()["id"]
    for _ in range(500):
        batch = client.get(f"/v1/batches/{batch_id}").json()
        if batch["status"] == "done":
            break
    # 30% of calls fail; three attempts leave about 0.3 ** 3 = 2.7% failed, so about 5 of 200.
    assert batch["completed"] + batch["failed"] == 200 and batch["completed"] >= 180
    assert fake_provider.served["200"] == batch["completed"]

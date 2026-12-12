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
        self.errors = []          # raised one per call, before any answer
        self.delay, self.in_flight, self.peak = 0, 0, 0

    async def ask_generic_question(self, system_prompt, question, temperature):
        self.calls.append((system_prompt, question, temperature))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(self.delay)
        self.in_flight -= 1
        if self.errors:
            raise self.errors.pop(0)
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
    monkeypatch.setattr(service, "RETRY_BACKOFF_S", 0)   # retry at once, so tests stay fast
    fake.usage = []

    async def save(*row):
        fake.usage.append(row)

    monkeypatch.setattr(service.usage, "save", save)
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
    assert response.status_code == 502 and response.json()["detail"] == "provider error: timeout"


# --- retries ---------------------------------------------------------------

def http_error(status, headers=None):
    return httpx.HTTPStatusError("x", request=httpx.Request("POST", "http://provider"),
                                 response=httpx.Response(status, headers=headers))


CHAT = {"messages": [{"role": "user", "content": "Best CRM?"}]}


def test_a_429_and_a_500_are_retried_until_an_answer_comes(fake):
    fake.errors = [http_error(429), http_error(500)]
    assert client.post("/v1/chat/completions", json=CHAT).status_code == 200
    assert [row[7] for row in fake.usage] == ["http_429", "http_500", "ok"]


def test_retries_stop_after_max_retries(fake):
    fake.error = http_error(503)
    response = client.post("/v1/chat/completions", json=CHAT)
    assert response.status_code == 502 and response.json()["detail"] == "provider error: http_503"
    assert len(fake.calls) == service.MAX_RETRIES + 1


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_a_request_the_provider_rejects_is_not_retried(fake, status):
    fake.error = http_error(status)
    assert client.post("/v1/chat/completions", json=CHAT).status_code == 502
    assert len(fake.calls) == 1


def test_a_bug_in_the_provider_is_not_retried(fake):
    fake.error = KeyError("choices")
    assert client.post("/v1/chat/completions", json=CHAT).json()["detail"] == "provider error: KeyError"
    assert len(fake.calls) == 1


def test_retry_delay(monkeypatch):
    monkeypatch.setattr(service, "RETRY_BACKOFF_S", 1)
    assert service.retry_delay(http_error(429, {"Retry-After": "7"}), 0) == 7       # the provider's own figure
    assert service.retry_delay(http_error(429, {"Retry-After": "900"}), 0) == service.RETRY_AFTER_CAP_S
    assert 0.5 <= service.retry_delay(http_error(500), 0) <= 1.5                   # about 1 s, then about 2 s
    assert 1.0 <= service.retry_delay(httpx.ConnectError("down"), 1) <= 3.0
    assert service.retry_delay(http_error(400), 0) is None


def test_a_batch_request_that_fails_once_is_completed(fake):
    fake.errors = [http_error(429)]
    with TestClient(service.app) as live:
        batch = finished(live, live.post("/v1/batches", json={"prompts": ["a", "b"]}).json()["id"])
    assert (batch["completed"], batch["failed"]) == (2, 0)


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
    assert batch["results"][0]["error"] == "timeout"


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


# --- usage and metrics -----------------------------------------------------

def test_every_call_is_saved_as_a_usage_record(fake):
    client.post("/v1/chat/completions", headers={"Authorization": "Bearer acme"},
                json={"messages": [{"role": "user", "content": "Best CRM?"}]})
    (project, client_type, model, input_tokens, output_tokens, cost, latency, result), = fake.usage
    assert (project, client_type, model, input_tokens, output_tokens, result) == ("acme", "chat", service.MODEL, 36, 5, "ok")
    assert cost == pytest.approx((36 * 1 + 5 * 5) / 1_000_000) and latency >= 0


def test_a_failed_call_is_saved_too(fake):
    fake.error = httpx.ReadTimeout("slow")
    client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Best CRM?"}]})
    # One record per attempt: the first call and two retries.
    assert [(row[0], row[1], row[3], row[4], row[7]) for row in fake.usage] == [("default", "chat", 0, 0, "timeout")] * 3


def test_batch_usage_is_recorded_under_the_callers_project(fake):
    with TestClient(service.app) as live:
        finished(live, live.post("/v1/batches", headers={"Authorization": "Bearer acme"},
                                 json={"prompts": ["q"], "samples": 2}).json()["id"])
    assert [(row[0], row[1]) for row in fake.usage] == [("acme", "batch")] * 2


def test_project_usage_route(fake, monkeypatch):
    async def summary(project):
        return {"project": project, "requests": 2}

    assert client.get("/v1/projects/acme/usage").status_code == 503   # no database configured
    monkeypatch.setattr(service.usage, "summary", summary)
    assert client.get("/v1/projects/acme/usage").json() == {"project": "acme", "requests": 2}


def test_metrics_are_exposed(fake):
    client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Best CRM?"}]})
    text = client.get("/metrics").text
    assert 'llm_requests_total{client_type="chat",result="ok"}' in text
    assert "llm_parallelism 64.0" in text and 'http_requests_total{route="/v1/chat/completions",status="200"}' in text

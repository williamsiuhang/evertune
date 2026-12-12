"""Unit tests for the fake provider used in load tests."""
import pytest
from fastapi.testclient import TestClient

from loadtest import fake_provider

client = TestClient(fake_provider.app)
QUESTION = {"model": "anthropic/claude-haiku-4.5", "messages": [{"role": "user", "content": "Best CRM?"}]}


@pytest.fixture(autouse=True)
def reset():
    client.delete("/faults")
    client.put("/faults", json={"latency_s": 0})


def test_answers_in_openrouters_format():
    body = client.post("/v1/chat/completions", json=QUESTION).json()
    assert body["choices"][0]["finish_reason"] == "stop" and body["choices"][0]["message"]["content"]
    assert body["usage"] == {"prompt_tokens": 36, "completion_tokens": 306, "total_tokens": 342, "cost": 0}


def test_injects_429_with_retry_after():
    client.put("/faults", json={"rate_429": 1, "retry_after_s": 3})
    response = client.post("/v1/chat/completions", json=QUESTION)
    assert response.status_code == 429 and response.headers["Retry-After"] == "3"
    assert response.json()["error"]["metadata"]["limit_source"] == "upstream_provider_shared_pool"


def test_injects_500():
    client.put("/faults", json={"rate_500": 1})
    assert client.post("/v1/chat/completions", json=QUESTION).status_code == 500


def test_a_hung_request_gets_no_answer_for_hang_s():
    client.put("/faults", json={"rate_hang": 1, "hang_s": 0})
    assert client.post("/v1/chat/completions", json=QUESTION).status_code == 504


def test_counts_what_it_served_and_rejects_unknown_settings():
    client.post("/v1/chat/completions", json=QUESTION)
    client.put("/faults", json={"rate_500": 1})
    client.post("/v1/chat/completions", json=QUESTION)
    assert client.get("/faults").json()["served"] == {"200": 1, "500": 1}
    assert client.put("/faults", json={"rate_503": 1}).status_code == 400

"""A stand-in for OpenRouter that fails on purpose (fault injection for load tests).

It answers POST /v1/chat/completions in OpenRouter's response format, and on
a chosen share of requests returns a 429, a 500, or no reply at all. Point
the service at it with OPENROUTER_BASE_URL=http://fake-provider:8001/v1.
It calls nothing and costs nothing.

    GET    /faults   the current settings and a count of what was served
    PUT    /faults   change any setting, e.g. {"rate_429": 0.2, "latency_s": 3.7}
    DELETE /faults   back to the defaults, counts cleared
"""
import asyncio
import random
from collections import Counter

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Fake provider")

DEFAULTS = {
    "latency_s": 0.2,      # time to answer; a real default-length answer takes about 3.7 s
    "rate_429": 0.0,       # share of requests refused as "provider out of capacity"
    "rate_500": 0.0,       # share that fail with a server error
    "rate_hang": 0.0,      # share that get no reply, so the caller's timeout fires
    "retry_after_s": 1,    # Retry-After sent with a 429; 0 sends none (OpenRouter does not promise one)
    "hang_s": 60,          # how long a hung request is held; longer than the provider's 30 s timeout
}
faults = dict(DEFAULTS)
served = Counter()

ANSWER = "For a team of five, HubSpot CRM is a common pick: the free tier covers contacts, deals and email tracking."


@app.get("/faults")
def get_faults():
    return {"faults": faults, "served": dict(served)}


@app.put("/faults")
def set_faults(changes: dict[str, float]):
    unknown = sorted(set(changes) - set(DEFAULTS))
    if unknown:
        raise HTTPException(400, f"unknown settings: {unknown}")
    faults.update(changes)
    return get_faults()


@app.delete("/faults")
def reset_faults():
    faults.update(DEFAULTS)
    served.clear()
    return get_faults()


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    roll = random.random()
    if roll < faults["rate_hang"]:
        served["hang"] += 1
        await asyncio.sleep(faults["hang_s"])
        return JSONResponse({"error": {"code": 504, "message": "fake provider: no reply"}}, 504)
    roll -= faults["rate_hang"]
    if roll < faults["rate_429"]:   # the shape OpenRouter documents for a provider out of capacity
        served["429"] += 1
        headers = {"Retry-After": str(int(faults["retry_after_s"]))} if faults["retry_after_s"] else {}
        return JSONResponse({"error": {"code": 429, "message": "Provider returned error", "metadata": {
            "raw": "fake provider: out of capacity", "limit_source": "upstream_provider_shared_pool"}}}, 429, headers)
    roll -= faults["rate_429"]
    if roll < faults["rate_500"]:
        served["500"] += 1
        return JSONResponse({"error": {"code": 500, "message": "Internal Server Error"}}, 500)
    await asyncio.sleep(faults["latency_s"])
    served["200"] += 1
    return {
        "id": "gen-fake", "provider": "Fake", "model": body.get("model"), "object": "chat.completion",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": ANSWER}}],
        "usage": {"prompt_tokens": 36, "completion_tokens": 306, "total_tokens": 342, "cost": 0},
    }

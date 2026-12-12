"""LLM service: an OpenAI-compatible HTTP API in front of the provider.

Chat: Open WebUI (or any OpenAI client) calls /v1/models and
/v1/chat/completions; each chat request becomes one `ask_generic_question`
call. Out of scope by design: streaming and multi-turn memory (only the
last user message is sent).

Batch: POST /v1/batches accepts prompts x samples and returns at once;
GET /v1/batches/{id} reports progress and results. Batches are kept in
memory, so they are lost when the service restarts.

Both share one concurrency limit of parallelism(). Batch work may use all
of it except a few slots kept free for chat, so a person is not left
waiting behind a large batch.

A provider call that fails with a 429, a 5xx, a timeout or a dropped
connection is tried again, up to MAX_RETRIES times.

Every provider call is counted in Prometheus metrics (GET /metrics) and
saved as a usage record (GET /v1/projects/{id}/usage). The project is the
caller's bearer token; real auth is out of scope.
"""
import asyncio
import logging
import os
import random
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from llm import LLM, OpenRouter
from service import metrics, usage

MODEL = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5")



@asynccontextmanager
async def lifespan(app):
    await usage.connect()
    yield


app = FastAPI(title="LLM service", lifespan=lifespan)
llm = OpenRouter()
metrics.PARALLELISM.set(llm.parallelism())
# At most parallelism() requests reach the provider at once; the rest wait here.
slots = asyncio.Semaphore(llm.parallelism())
# Batch work waits here first, which leaves CHAT_RESERVED slots that only chat can take.
CHAT_RESERVED = int(os.getenv("CHAT_RESERVED", "8"))   # 8 is a guess at peak concurrent chats; not measured
batch_slots = asyncio.Semaphore(llm.parallelism() - CHAT_RESERVED)
metrics.CHAT_RESERVED.set(CHAT_RESERVED)
# Refuse new batches beyond this backlog: about 10 minutes of work at the
# 17 answers per second that 64 in flight gives (docs/findings.md, H).
MAX_PENDING = int(os.getenv("MAX_PENDING", "10000"))
# Extra attempts after a failed provider call, and the wait before the first
# one; each further wait doubles. A 429 that carries Retry-After waits that long instead.
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "2"))
RETRY_BACKOFF_S = float(os.getenv("RETRY_BACKOFF_S", "1"))
RETRY_AFTER_CAP_S = 30     # never wait longer than this on the provider's say-so
batches: dict[str, dict] = {}
pending = 0                # batch requests accepted but not finished
running = set()            # keeps batch tasks alive until they finish


class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[Message]
    temperature: float = 1.0


class BatchRequest(BaseModel):
    prompts: list[str]
    samples: int = 1       # how many times to ask each prompt
    system_prompt: str = ""
    temperature: float = 1.0


def project_of(authorization: str | None) -> str:
    return (authorization or "").removeprefix("Bearer ").strip() or "default"


def outcome(error: Exception) -> str:
    """A short name for a failed provider call: 'http_429', 'timeout', 'connection', or the exception's name."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"http_{error.response.status_code}"
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    if isinstance(error, httpx.TransportError):
        return "connection"
    return type(error).__name__


def retry_delay(error: Exception, attempt: int) -> float | None:
    """Seconds to wait before trying again, or None when a retry cannot help."""
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status != 429 and status < 500:   # 400, 401, 402, 403, 404 fail the same way every time (docs/findings.md, D)
            return None
        retry_after = error.response.headers.get("Retry-After", "")
        if retry_after.isdigit():
            return min(int(retry_after), RETRY_AFTER_CAP_S)
    elif not isinstance(error, httpx.TransportError):   # timeouts and dropped connections are retried
        return None
    # 1 s, 2 s, 4 s..., spread out so requests that failed together do not all return together.
    return RETRY_BACKOFF_S * 2 ** attempt * random.uniform(0.5, 1.5)


async def ask(client_type: str, project: str, system: str, question: str, temperature: float) -> LLM.SimpleResponse:
    """One question under the concurrency limit, with retries. Raises the last error if every attempt fails."""
    queued = time.perf_counter()
    if client_type == "batch":
        await batch_slots.acquire()
    try:
        async with slots:
            metrics.QUEUE_WAIT.labels(client_type).observe(time.perf_counter() - queued)
            for attempt in range(MAX_RETRIES + 1):
                try:
                    return await call(client_type, project, system, question, temperature)
                except Exception as error:
                    delay = retry_delay(error, attempt)
                    if delay is None or attempt == MAX_RETRIES:
                        raise
                    metrics.RETRIES.labels(client_type, outcome(error)).inc()
                    # The slot is kept while waiting, so a provider that is pushing back gets fewer calls.
                    await asyncio.sleep(delay)
    finally:
        if client_type == "batch":
            batch_slots.release()


async def call(client_type: str, project: str, system: str, question: str, temperature: float) -> LLM.SimpleResponse:
    """One provider call, counted in the metrics and saved as a usage record whether it works or not."""
    answer, result, started = None, "cancelled", time.perf_counter()
    metrics.IN_FLIGHT.inc()
    try:
        answer = await llm.ask_generic_question(system, question, temperature)
        result = "ok"
        return answer
    except Exception as error:
        result = outcome(error)
        raise
    finally:
        metrics.IN_FLIGHT.dec()
        await record(client_type, project, answer, result, time.perf_counter() - started)


async def record(client_type: str, project: str, answer, result: str, latency: float):
    input_tokens, output_tokens = (answer.input_tokens, answer.output_tokens) if answer else (0, 0)
    cost = usage.cost_usd(MODEL, input_tokens, output_tokens)
    metrics.REQUESTS.labels(client_type, result).inc()
    metrics.LATENCY.labels(client_type).observe(latency)
    metrics.TOKENS.labels("input").inc(input_tokens)
    metrics.TOKENS.labels("output").inc(output_tokens)
    metrics.COST.inc(cost)
    try:
        await usage.save(project, client_type, MODEL, input_tokens, output_tokens, cost, latency, result)
    except Exception:   # a database problem must not fail a request that was already paid for
        logging.getLogger(__name__).exception("could not save the usage record")


@app.middleware("http")
async def count_http_requests(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    path = route.path if route else "unmatched"
    metrics.HTTP_REQUESTS.labels(path, response.status_code).inc()
    metrics.HTTP_LATENCY.labels(path).observe(time.perf_counter() - started)
    return response


@app.get("/metrics")
def prometheus_metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/v1/projects/{project_id}/usage")
async def project_usage(project_id: str):
    summary = await usage.summary(project_id)
    if summary is None:
        raise HTTPException(503, "usage storage is not configured")
    return summary


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "openrouter"}]}


@app.post("/v1/chat/completions")
async def chat(request: ChatRequest, authorization: str | None = Header(None)):
    system = next((m.content for m in request.messages if m.role == "system"), "")
    question = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
    if not question.strip():
        raise HTTPException(400, "no user message")
    try:
        answer = await ask("chat", project_of(authorization), system, question, request.temperature)
    except Exception as error:   # every attempt failed
        raise HTTPException(502, f"provider error: {outcome(error)}")
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": MODEL,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": answer.answer}}],
        "usage": {
            "prompt_tokens": answer.input_tokens,
            "completion_tokens": answer.output_tokens,
            "total_tokens": answer.input_tokens + answer.output_tokens,
        },
    }


@app.post("/v1/batches", status_code=202)
async def create_batch(request: BatchRequest, authorization: str | None = Header(None)):
    global pending
    total = len(request.prompts) * request.samples
    if total < 1:
        raise HTTPException(400, "a batch needs at least one prompt and one sample")
    if pending + total > MAX_PENDING:
        raise HTTPException(429, "too much batch work is queued; try again later")
    pending += total
    metrics.BATCH_PENDING.set(pending)
    batch = {"id": uuid.uuid4().hex, "status": "running", "total": total, "completed": 0, "failed": 0, "results": []}
    batches[batch["id"]] = batch
    task = asyncio.create_task(run_batch(batch, request, project_of(authorization)))
    running.add(task)
    task.add_done_callback(running.discard)
    return {"id": batch["id"], "status": batch["status"], "total": total}


@app.get("/v1/batches/{batch_id}")
def get_batch(batch_id: str):
    if batch_id not in batches:
        raise HTTPException(404, "no such batch")
    return batches[batch_id]


async def run_batch(batch: dict, request: BatchRequest, project: str):
    async def one(prompt: str, sample: int):
        global pending
        result = {"prompt": prompt, "sample": sample}
        try:
            answer = await ask("batch", project, request.system_prompt, prompt, request.temperature)
            result |= {"answer": answer.answer, "input_tokens": answer.input_tokens, "output_tokens": answer.output_tokens}
            batch["completed"] += 1
        except Exception as error:  # one failed request must not stop the rest of the batch
            result["error"] = outcome(error)
            batch["failed"] += 1
        batch["results"].append(result)
        pending -= 1
        metrics.BATCH_PENDING.set(pending)

    await asyncio.gather(*(one(prompt, sample) for prompt in request.prompts for sample in range(request.samples)))
    batch["status"] = "done"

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
"""
import asyncio
import os
import time
import uuid

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from llm import OpenRouter

MODEL = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5")

app = FastAPI(title="LLM service")
llm = OpenRouter()
# At most parallelism() requests reach the provider at once; the rest wait here.
slots = asyncio.Semaphore(llm.parallelism())
# Batch work waits here first, which leaves CHAT_RESERVED slots that only chat can take.
CHAT_RESERVED = 8          # a guess at peak concurrent chats; not measured
batch_slots = asyncio.Semaphore(llm.parallelism() - CHAT_RESERVED)
# Refuse new batches beyond this backlog: about 10 minutes of work at the
# 17 answers per second that 64 in flight gives (docs/findings.md, H).
MAX_PENDING = 10_000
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


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "openrouter"}]}


@app.post("/v1/chat/completions")
async def chat(request: ChatRequest):
    system = next((m.content for m in request.messages if m.role == "system"), "")
    question = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
    if not question.strip():
        raise HTTPException(400, "no user message")
    async with slots:
        try:
            answer = await llm.ask_generic_question(system, question, request.temperature)
        except httpx.HTTPError as error:
            raise HTTPException(502, f"provider error: {type(error).__name__}")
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
async def create_batch(request: BatchRequest):
    global pending
    total = len(request.prompts) * request.samples
    if total < 1:
        raise HTTPException(400, "a batch needs at least one prompt and one sample")
    if pending + total > MAX_PENDING:
        raise HTTPException(429, "too much batch work is queued; try again later")
    pending += total
    batch = {"id": uuid.uuid4().hex, "status": "running", "total": total, "completed": 0, "failed": 0, "results": []}
    batches[batch["id"]] = batch
    task = asyncio.create_task(run_batch(batch, request))
    running.add(task)
    task.add_done_callback(running.discard)
    return {"id": batch["id"], "status": batch["status"], "total": total}


@app.get("/v1/batches/{batch_id}")
def get_batch(batch_id: str):
    if batch_id not in batches:
        raise HTTPException(404, "no such batch")
    return batches[batch_id]


async def run_batch(batch: dict, request: BatchRequest):
    async def ask(prompt: str, sample: int):
        global pending
        result = {"prompt": prompt, "sample": sample}
        try:
            async with batch_slots, slots:
                answer = await llm.ask_generic_question(request.system_prompt, prompt, request.temperature)
            result |= {"answer": answer.answer, "input_tokens": answer.input_tokens, "output_tokens": answer.output_tokens}
            batch["completed"] += 1
        except Exception as error:  # one failed request must not stop the rest of the batch
            result["error"] = type(error).__name__
            batch["failed"] += 1
        batch["results"].append(result)
        pending -= 1

    await asyncio.gather(*(ask(prompt, sample) for prompt in request.prompts for sample in range(request.samples)))
    batch["status"] = "done"

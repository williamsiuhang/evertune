"""LLM service: an OpenAI-compatible HTTP API in front of the provider.

Step 1 of the design: chat only. Open WebUI (or any OpenAI client) calls
/v1/models and /v1/chat/completions; each chat request becomes one
`ask_generic_question` call. Out of scope by design: streaming and
multi-turn memory (only the last user message is sent).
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


class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    messages: list[Message]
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

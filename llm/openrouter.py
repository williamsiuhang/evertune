"""OpenRouter provider: the naive version, one HTTP call per question.

Deliberately as small as the Together provider. It does not yet retry, or
check for truncated answers; those come later, one step at a time (#11).
"""
import os

import httpx

from llm import LLM


class OpenRouter(LLM):
    def __init__(self, transport=None):  # transport: tests pass a fake server
        self.__model = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-4.5")
        self.__client = httpx.AsyncClient(
            base_url=os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
            headers={"Authorization": f"Bearer {os.getenv('OPENROUTER_API_KEY')}"},
            timeout=30,  # the slowest of 8,032 requests took 5.6 s (docs/findings.md, H)
            transport=transport,
        )

    def parallelism(self):
        # Default 64: half of the 128 in flight that ran clean (docs/findings.md, H).
        return int(os.getenv("OPENROUTER_PARALLELISM", "64"))

    async def ask_generic_question(self, system_prompt: str, question: str, temperature: float) -> LLM.SimpleResponse:
        response = await self.__client.post("/chat/completions", json={
            "model": self.__model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": question},
            ],
            "temperature": temperature,
            "max_tokens": 1024,  # the longest of 8,032 answers was 404 tokens
        })
        response.raise_for_status()
        data = response.json()

        return LLM.SimpleResponse(
            answer=data["choices"][0]["message"]["content"],
            input_tokens=data["usage"]["prompt_tokens"],
            output_tokens=data["usage"]["completion_tokens"],
        )

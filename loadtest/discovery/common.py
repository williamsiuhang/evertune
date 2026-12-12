"""Shared helpers for phase 0 discovery experiments (issue #2).

Throwaway code: nothing outside `loadtest/discovery/` may import this module
(see AGENTS.md, "Discovery rules"). It only exists so each experiment
script reads settings, calls OpenRouter, loads prompts and records
results the same way, which keeps runs comparable.

Configuration comes from environment variables (documented in CONTRIBUTING.md).
A `.env` file in the repo root is read too; the shell takes priority.

    OPENROUTER_API_KEY   the key Evertune supplied (required for real calls)
    OPENROUTER_MODEL     model ID (default: anthropic/claude-haiku-4.5)
    OPENROUTER_BASE_URL  API root (default: https://openrouter.ai/api/v1)

Client choice: plain `httpx` against the OpenAI-compatible endpoint, not
the `openai` SDK. Discovery needs the untouched JSON body, the status code
and the response headers; an SDK would parse those into its own types and
could hide OpenRouter-only fields (provider, native_finish_reason, cost).
The provider built in phase 2 makes its own choice.

The API key is never written to results or printed.
"""

import json
import os
import platform
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

EXPERIMENTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXPERIMENTS_DIR.parent.parent
RESULTS_DIR = EXPERIMENTS_DIR / "results"
PROMPTS_FILE = EXPERIMENTS_DIR / "prompts.json"

DEFAULT_MODEL = "anthropic/claude-haiku-4.5"  # the owner's choice, tracker #1 (the key cannot reach Gemini or GPT)
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"  # from the take-home README

# Generous on purpose: discovery wants to see how slow a request can get,
# not cut it off. Experiment D tests short timeouts separately.
REQUEST_TIMEOUT_S = 120.0

# Response headers worth keeping: rate-limit and retry hints, plus request IDs
# for support. Everything else (cookies, CDN noise) is dropped.
KEPT_HEADER_PREFIXES = ("x-ratelimit", "retry-after", "x-request-id", "cf-ray", "x-generation-id")


@dataclass(frozen=True)
class Settings:
    """Where requests go. `api_key` is excluded from repr so it cannot leak into logs."""

    model: str
    base_url: str
    api_key: str = field(repr=False)


def _load_dotenv() -> None:
    """Copy KEY=VALUE lines from the repo's .env into os.environ, without overriding the shell."""
    path = REPO_ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def load_settings(require_key: bool = True) -> Settings:
    """Read settings from the environment and `.env`.

    Raises:
        SystemExit: if `require_key` is true and OPENROUTER_API_KEY is empty.
            Failing here, before any request, is deliberate: the existing
            Together provider only finds a missing setting when the server
            rejects a request.
    """
    _load_dotenv()
    api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if require_key and not api_key:
        sys.exit("OPENROUTER_API_KEY is not set. Put it in .env (see .env.example and CONTRIBUTING.md).")
    return Settings(
        model=os.environ.get("OPENROUTER_MODEL") or DEFAULT_MODEL,
        base_url=(os.environ.get("OPENROUTER_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
        api_key=api_key,
    )


def make_client(settings: Settings) -> httpx.AsyncClient:
    """An async HTTP client with the Bearer key set. Use it as `async with`."""
    return httpx.AsyncClient(
        base_url=settings.base_url,
        headers={"Authorization": f"Bearer {settings.api_key}"},
        timeout=REQUEST_TIMEOUT_S,
    )


def _kept_headers(headers: httpx.Headers) -> dict:
    return {k: v for k, v in headers.items() if k.lower().startswith(KEPT_HEADER_PREFIXES)}


async def call(client: httpx.AsyncClient, method: str, path: str, body: dict | None = None) -> dict:
    """Send one request and return everything observed, without raising.

    Returns a dict with `latency_s`, and either `error` (the request never
    got an HTTP response: timeout, connection failure) or `status`, `headers`
    and `body`. `body` is the parsed JSON, or the raw text under `_text` if
    the response was not JSON. Note that OpenRouter can report a failure
    inside an HTTP 200 body, so `status == 200` does not mean success; see
    `chat_outcome`.
    """
    started = time.perf_counter()
    try:
        response = await client.request(method, path, json=body)
    except httpx.HTTPError as exc:  # discovery: record every failure shape, don't hide any
        return {
            "latency_s": round(time.perf_counter() - started, 3),
            "error": {"type": type(exc).__name__, "message": str(exc)},
        }
    try:
        parsed = response.json()
    except ValueError:
        parsed = {"_text": response.text[:2000]}
    return {
        "latency_s": round(time.perf_counter() - started, 3),
        "status": response.status_code,
        "headers": _kept_headers(response.headers),
        "body": parsed,
    }


async def chat(client: httpx.AsyncClient, model: str, system_prompt: str, question: str, **params) -> dict:
    """One chat completion. `params` are added to the request body as given
    (temperature, max_tokens, reasoning, provider, ...); none are set by default."""
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": question})
    result = await call(client, "POST", "/chat/completions", {"model": model, "messages": messages, **params})
    result["request_params"] = params
    return result


def chat_outcome(result: dict) -> dict:
    """Flatten the fields every experiment compares, from a `chat` result.

    `ok` is true only when there is an HTTP 200, no error object at the top
    level or on the choice, and non-empty answer text.
    """
    if "error" in result:
        return {"ok": False, "failure": f"transport:{result['error']['type']}"}
    body = result["body"] if isinstance(result["body"], dict) else {}
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = body.get("usage") or {}
    error = body.get("error") or choice.get("error")
    text = message.get("content")
    failure = None
    if result["status"] != 200:
        failure = f"http:{result['status']}"
    elif error:
        failure = f"error_in_200:{error.get('code')}"
    elif not text:
        failure = f"empty_answer:{choice.get('finish_reason')}"
    return {
        "ok": failure is None,
        "failure": failure,
        "status": result["status"],
        "error": error,
        "text": text,
        "provider": body.get("provider"),
        "model": body.get("model"),
        "finish_reason": choice.get("finish_reason"),
        "native_finish_reason": choice.get("native_finish_reason"),
        "has_reasoning_text": bool(message.get("reasoning")),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
        "total_tokens": usage.get("total_tokens"),
        "cost_usd": usage.get("cost"),
    }


def load_prompts() -> dict:
    """Return the shared prompt set: {"system_prompt": str, "prompts": [...]}."""
    return json.loads(PROMPTS_FILE.read_text())


def run_metadata(settings: Settings, experiment: str, params: dict) -> dict:
    """Everything needed to reproduce or compare a run (AGENTS.md, discovery rules).

    The upstream provider is recorded per request (in each result), because
    OpenRouter can route two requests in one run to different providers.
    """
    return {
        "experiment": experiment,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "base_url": settings.base_url,
        "model": settings.model,
        "params": params,
        "httpx_version": httpx.__version__,
        "python_version": platform.python_version(),
    }


def save_results(experiment: str, payload: dict) -> Path:
    """Write one run's results to loadtest/discovery/results/<experiment>_<UTC time>.json."""
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = RESULTS_DIR / f"{experiment}_{stamp}.json"
    path.write_text(json.dumps(payload, indent=2, default=str))
    return path

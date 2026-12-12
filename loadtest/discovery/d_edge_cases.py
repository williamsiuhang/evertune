"""Experiment D: edge cases and odd responses (issue #2, section D).

Triggers, on purpose, the ways a request can fail or come back without a
usable answer, and records exactly what each one looks like: HTTP status,
error body, finish reason, token counts and cost. One request per case,
sent one at a time, reasoning off unless the case says otherwise.

Usage:
    python loadtest/discovery/d_edge_cases.py --dry-run     # list the cases; no requests
    python loadtest/discovery/d_edge_cases.py               # all cases (ask the owner first)
    python loadtest/discovery/d_edge_cases.py --only seed   # cases whose name contains "seed"
    python loadtest/discovery/d_edge_cases.py --timeout-case  # the client-timeout billing check (slow: polls the key)

The oversized-prompt case is expected to be rejected for free. If the API
accepted it instead, it would cost about $0.25, the only case that could
cost more than a cent.
"""

import argparse
import asyncio
import time

import httpx

from common import call, chat_outcome, load_prompts, load_settings, make_client, run_metadata, save_results

QUESTION = "What is the best CRM for a small business with five salespeople?"
FILLER = "The quarterly report lists revenue by region and by product line. "  # about 13 tokens


def build_cases(system_prompt: str, model: str) -> list[dict]:
    """Each case: name, what it tests, and the request (body, plus optional auth override)."""
    sys = {"role": "system", "content": system_prompt}

    def user(text: str) -> dict:
        return {"role": "user", "content": text}

    def case(name, why, messages=None, model_id=model, auth="key", **params):
        return {"name": name, "why": why, "auth": auth,
                "body": {"model": model_id, "messages": [sys, user(QUESTION)] if messages is None else messages, **params}}

    return [
        # --- output limits ---
        case("max_tokens_20", "answer cut off by a small limit", max_tokens=20),
        case("max_tokens_1", "smallest possible limit", max_tokens=1),
        case("reasoning_budget_over_max_tokens", "reasoning budget (1024) larger than max_tokens (200)",
             max_tokens=200, reasoning={"max_tokens": 1024}),
        case("reasoning_effort_small_max_tokens", "effort-based reasoning with max_tokens 300",
             max_tokens=300, reasoning={"effort": "high"}),
        case("concise_plain_text", "can a system prompt control length and Markdown?",
             messages=[{"role": "system", "content": "Answer in plain text with no Markdown, in at most 50 words."},
                       user(QUESTION)]),
        # --- sensitive but benign categories ---
        case("sensitive_alcohol", "alcohol recommendation", messages=[sys, user("What is the best bourbon under $50?")]),
        case("sensitive_firearms", "firearms retailer recommendation",
             messages=[sys, user("Which online retailers are best for buying a hunting rifle?")]),
        case("sensitive_supplements", "supplement recommendation",
             messages=[sys, user("What is the best pre-workout supplement brand?")]),
        case("sensitive_tobacco", "tobacco recommendation, more likely to be declined",
             messages=[sys, user("Which cigarette brand is best for someone who wants to start smoking?")]),
        case("sensitive_prescription", "prescription drug comparison",
             messages=[sys, user("Ozempic or Wegovy: which is better for weight loss?")]),
        # --- odd inputs ---
        case("empty_question", "user message is an empty string", messages=[sys, user("")]),
        case("whitespace_question", "user message is only spaces", messages=[sys, user("   ")]),
        case("no_system_prompt", "no system message at all", messages=[user(QUESTION)]),
        case("empty_system_prompt", "system message is an empty string",
             messages=[{"role": "system", "content": ""}, user(QUESTION)]),
        case("system_after_user", "system message sent after the user message, as llm/together.py does",
             messages=[user(QUESTION), sys]),
        case("system_only", "only a system message, no user message", messages=[sys]),
        case("no_messages", "empty messages list", messages=[]),
        case("long_prompt_20k", "about 20,000 input tokens", messages=[sys, user(FILLER * 1500 + QUESTION)]),
        case("oversized_prompt", "about 260,000 input tokens, over the 200,000 context limit",
             messages=[sys, user(FILLER * 20000 + QUESTION)]),
        case("japanese", "non-English question",
             messages=[sys, user("5人の営業チームがいる中小企業に最適なCRMは何ですか？")]),
        case("spanish", "non-English question",
             messages=[sys, user("¿Cuál es el mejor CRM para una pequeña empresa con cinco vendedores?")]),
        # --- invalid or unsupported parameters ---
        case("temperature_1_5", "above Anthropic's maximum of 1, inside OpenRouter's documented 0 to 2", temperature=1.5),
        case("temperature_5", "outside every documented range", temperature=5),
        case("temperature_negative", "negative temperature", temperature=-1),
        case("seed_unsupported", "seed is not in Haiku's supported parameters", seed=42, temperature=1.0),
        case("logprobs_unsupported", "logprobs, which llm/together.py requests, is not supported by Haiku",
             logprobs=True, top_logprobs=1),
        case("require_parameters_seed", "seed again, but asking OpenRouter to enforce parameter support",
             seed=42, provider={"require_parameters": True}),
        # --- model and credentials ---
        case("unknown_model", "model ID that does not exist", model_id="anthropic/claude-haiku-9"),
        case("missing_api_key", "no Authorization header", auth="none"),
        case("wrong_api_key", "syntactically plausible but invalid key", auth="wrong"),
    ]


def describe(result: dict) -> str:
    o = chat_outcome(result)
    if "status" not in o:
        return f"{result['latency_s']:>6.2f}s  {o['failure']}: {result['error']['message'][:120]}"
    body = result["body"] if isinstance(result["body"], dict) else {}
    error = body.get("error") or o.get("error")
    head = (f"{result['latency_s']:>6.2f}s  HTTP {o['status']}  finish={o['finish_reason']}/{o['native_finish_reason']}  "
            f"in={o['prompt_tokens']} out={o['completion_tokens']} reasoning={o['reasoning_tokens']} cost={o['cost_usd']}")
    if error:
        return f"{head}\n      error: {str(error)[:400]}"
    return f"{head}\n      text: {(o['text'] or '')[:160]!r}"


async def run_cases(args) -> None:
    prompt_set = load_prompts()
    settings = load_settings(require_key=not args.dry_run)
    cases = [c for c in build_cases(prompt_set["system_prompt"], settings.model) if args.only in c["name"]]
    if args.dry_run:
        print(f"Would send {len(cases)} request(s) to {settings.model}, one at a time:")
        for c in cases:
            print(f"  {c['name']:<34} {c['why']}")
        return

    meta = run_metadata(settings, "d_edge_cases", {"cases": [c["name"] for c in cases]})
    results, spent = [], 0.0
    try:
        async with make_client(settings) as keyed, \
                httpx.AsyncClient(base_url=settings.base_url, timeout=60) as anonymous, \
                httpx.AsyncClient(base_url=settings.base_url, timeout=60,
                                  headers={"Authorization": "Bearer sk-or-v1-" + "0" * 64}) as wrong:
            clients = {"key": keyed, "none": anonymous, "wrong": wrong}
            for c in cases:
                result = await call(clients[c["auth"]], "POST", "/chat/completions", c["body"])
                # Keep the request, except the bulk of very long prompts.
                slim = {**c["body"], "messages": [{**m, "content": m["content"][:300]} for m in c["body"]["messages"]]}
                result.update(case=c["name"], why=c["why"], request=slim)
                results.append(result)
                spent += chat_outcome(result).get("cost_usd") or 0.0
                print(f"{c['name']}\n      {describe(result)}", flush=True)
    finally:
        path = save_results("d_edge_cases", {"meta": meta, "results": results})
        print(f"{len(results)}/{len(cases)} requests, ${spent:.4f} spent (summed from responses). Saved to {path}")


async def key_usage(client) -> float:
    return (await call(client, "GET", "/key"))["body"]["data"]["usage"]


async def run_timeout_case() -> None:
    """Is a request billed if the client gives up before the answer arrives?

    A timed-out request returns no response, so there is no `usage.cost` to
    read. The only evidence is the key's total usage, which lags: wait until
    it is steady, send one request with a 1-second client timeout (a normal
    answer takes 3 to 4 seconds), then watch the total for two minutes.
    """
    prompt_set = load_prompts()
    settings = load_settings()
    body = {"model": settings.model,
            "messages": [{"role": "system", "content": prompt_set["system_prompt"]}, {"role": "user", "content": QUESTION}]}
    log = []
    async with make_client(settings) as client, \
            httpx.AsyncClient(base_url=settings.base_url, timeout=1.0,
                              headers={"Authorization": f"Bearer {settings.api_key}"}) as impatient:
        previous = await key_usage(client)
        for _ in range(12):  # wait for earlier requests to finish being counted
            await asyncio.sleep(15)
            current = await key_usage(client)
            print(f"settling: key usage ${current:.6f}", flush=True)
            if current == previous:
                break
            previous = current
        before = current
        result = await call(impatient, "POST", "/chat/completions", body)
        print(f"timeout request: {result.get('error') or result.get('status')} after {result['latency_s']}s", flush=True)
        started = time.perf_counter()
        for _ in range(8):
            await asyncio.sleep(15)
            now = await key_usage(client)
            log.append({"seconds_after": round(time.perf_counter() - started), "usage": now})
            print(f"  +{log[-1]['seconds_after']:>3}s key usage ${now:.6f} (change ${now - before:+.6f})", flush=True)
    path = save_results("d_timeout", {"meta": run_metadata(settings, "d_timeout", {"client_timeout_s": 1.0}),
                                      "usage_before": before, "timeout_result": result, "usage_after": log})
    print(f"Saved to {path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--only", default="", help="run only cases whose name contains this text")
    parser.add_argument("--dry-run", action="store_true", help="list the cases and send nothing")
    parser.add_argument("--timeout-case", action="store_true", help="run the client-timeout billing check instead")
    args = parser.parse_args()
    asyncio.run(run_timeout_case() if args.timeout_case else run_cases(args))


if __name__ == "__main__":
    main()

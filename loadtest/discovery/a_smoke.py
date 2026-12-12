"""Experiment A: setup check and raw response anatomy (issue #2, section A).

Three steps, each saved in full so the fields can be studied afterwards
without paying for more requests:

1. Key info (free): the key's spending limit and what is left of it.
2. Model info (free): price, supported parameters and reasoning settings
   for the configured model, from OpenRouter's model list.
3. A few chat requests with *default* settings (no temperature, reasoning
   or token limit set), so we see what the model does out of the box.

Usage:
    python loadtest/discovery/a_smoke.py --dry-run     # show the plan; no network at all
    python loadtest/discovery/a_smoke.py --info-only   # steps 1 and 2 only; costs nothing
    python loadtest/discovery/a_smoke.py               # all steps: 3 paid requests (ask the owner first)
"""

import argparse
import asyncio

from common import chat, chat_outcome, call, load_prompts, load_settings, make_client, run_metadata, save_results

# One prompt per category except category_open, which experiment B covers;
# enough to see the response shape without spending on volume.
DEFAULT_PROMPT_IDS = ["rec-01", "cmp-01", "fact-03"]

# The key's label can contain part of the key, and the IDs identify the
# account; neither is needed to interpret results.
KEY_FIELDS_DROPPED = ("label", "creator_user_id", "organization_id", "workspace_id")


async def key_info(client) -> dict:
    """Step 1: GET /key, with identifying fields removed."""
    result = await call(client, "GET", "/key")
    data = result.get("body", {}).get("data") if isinstance(result.get("body"), dict) else None
    if isinstance(data, dict):
        for name in KEY_FIELDS_DROPPED:
            data.pop(name, None)
    return result


async def model_info(client, settings) -> dict:
    """Step 2: what OpenRouter says about the configured model.

    Three free lookups, because they answer different questions:
    - `visible_to_key`: model IDs in GET /models when sent with the key. The
      list is filtered by the key's restrictions, so it shows what the key
      is expected to reach.
    - `endpoints_for_key`: the upstream providers the key may use for the model.
    - `public_entry` and `public_endpoints`: the same without the key, for
      price, supported parameters and reasoning settings, and to see which
      providers the key's restrictions removed.
    """
    import httpx

    model = settings.model
    listed = await call(client, "GET", "/models")
    body = listed.get("body")
    visible = [m.get("id") for m in body.get("data", [])] if isinstance(body, dict) else []
    for_key = await call(client, "GET", f"/models/{model}/endpoints")
    async with httpx.AsyncClient(base_url=settings.base_url, timeout=60) as anonymous:
        public_list = await call(anonymous, "GET", "/models")
        public_endpoints = await call(anonymous, "GET", f"/models/{model}/endpoints")
    public_body = public_list.get("body")
    entries = public_body.get("data", []) if isinstance(public_body, dict) else []
    return {
        "visible_to_key": visible,
        "endpoints_for_key": _endpoints(for_key),
        "public_endpoints": _endpoints(public_endpoints),
        "public_entry": next((m for m in entries if m.get("id") == model), None),
    }


def _endpoints(result: dict) -> list | None:
    """The provider endpoints from a /models/<id>/endpoints result, or None if the call failed."""
    body = result.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    return data.get("endpoints") if isinstance(data, dict) else None


def describe_key(result: dict) -> str:
    data = (result.get("body") or {}).get("data") if "status" in result else None
    if not data:
        return f"FAILED {result.get('status') or result.get('error')}: {str(result.get('body'))[:200]}"
    return (
        f"limit=${data.get('limit')}  remaining=${data.get('limit_remaining')}  "
        f"used=${data.get('usage')}  resets={data.get('limit_reset')}  free_tier={data.get('is_free_tier')}"
    )


def describe_model(info: dict) -> str:
    entry = info["public_entry"]
    if not entry:
        return "NOT FOUND in OpenRouter's public model list"

    def per_million(value) -> str:
        try:
            return f"${float(value) * 1_000_000:.2f}/M"
        except (TypeError, ValueError):
            return str(value)

    def tags(endpoints) -> str:
        if endpoints is None:
            return "lookup failed"
        return ", ".join(
            f"{e.get('tag')} ({per_million(e.get('pricing', {}).get('prompt'))} in, "
            f"{per_million(e.get('pricing', {}).get('completion'))} out)"
            for e in endpoints
        ) or "NONE"

    pricing = entry.get("pricing") or {}
    return (
        f"list price: input {per_million(pricing.get('prompt'))}  output {per_million(pricing.get('completion'))}  "
        f"context={entry.get('context_length')}\n"
        f"    reasoning: {entry.get('reasoning')}\n"
        f"    supported_parameters: {entry.get('supported_parameters')}\n"
        f"    models visible to this key: {info['visible_to_key']}\n"
        f"    providers this key may use: {tags(info['endpoints_for_key'])}\n"
        f"    providers without the key:  {tags(info['public_endpoints'])}"
    )


def describe_chat(result: dict) -> str:
    """One line per request for the console."""
    o = chat_outcome(result)
    if "status" not in o:
        return f"FAILED {o['failure']}: {result['error']['message'][:200]}"
    if not o["ok"]:
        detail = o["error"] or str(result["body"])[:200]
        return f"{result['latency_s']:>6.2f}s  FAILED {o['failure']}: {detail}"
    text = o["text"].replace("\n", " ")
    return (
        f"{result['latency_s']:>6.2f}s  provider={o['provider']}  finish={o['finish_reason']}/{o['native_finish_reason']}  "
        f"in={o['prompt_tokens']} out={o['completion_tokens']} reasoning={o['reasoning_tokens']} "
        f"cost=${o['cost_usd']}  | {text[:80]}"
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--prompts", nargs="+", default=DEFAULT_PROMPT_IDS, help="prompt IDs to send")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and send nothing")
    parser.add_argument("--info-only", action="store_true", help="key and model info only; no paid requests")
    args = parser.parse_args()

    prompt_set = load_prompts()
    by_id = {p["id"]: p for p in prompt_set["prompts"]}
    chosen = [] if args.info_only else [by_id[i] for i in args.prompts]

    if args.dry_run:
        settings = load_settings(require_key=False)
        print(f"Target: {settings.model} at {settings.base_url}")
        print(f"API key: {'set' if settings.api_key else 'NOT SET (put it in .env)'}")
        print("Would send 2 free requests: GET /key, GET /models")
        print(f"Would send {len(chosen)} paid request(s), sequentially, with default settings.")
        print(f"System prompt: {prompt_set['system_prompt']!r}")
        for p in chosen:
            print(f"  {p['id']}: {p['question']}")
        return

    settings = load_settings()
    meta = run_metadata(settings, "a_smoke", {"prompt_ids": [p["id"] for p in chosen], "request_params": "defaults"})
    payload = {"meta": meta}

    async with make_client(settings) as client:
        payload["key_info"] = await key_info(client)
        print(f"Key:   {describe_key(payload['key_info'])}")
        payload["model_info"] = await model_info(client, settings)
        print(f"Model: {settings.model}  {describe_model(payload['model_info'])}")

        payload["results"] = []
        # Sequential on purpose: this measures a single request, not concurrency.
        for p in chosen:
            result = await chat(client, settings.model, prompt_set["system_prompt"], p["question"])
            result["prompt_id"] = p["id"]
            payload["results"].append(result)
            print(f"{p['id']:<8} {describe_chat(result)}")

    path = save_results("a_smoke", payload)
    print(f"Saved raw results to {path}")


if __name__ == "__main__":
    asyncio.run(main())

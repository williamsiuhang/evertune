"""Experiment B: reasoning sweep (issue #2, section B).

Sends the same 20 prompts at four reasoning settings to learn what
reasoning costs in latency and money, and whether it changes the answers.

Settings (OpenRouter's `reasoning` request parameter):
    off          no parameter; reasoning is off by default for Claude Haiku 4.5
    budget_1024  {"max_tokens": 1024}, the documented minimum budget
    budget_4096  {"max_tokens": 4096}
    effort_high  {"effort": "high"}, to see what budget an effort level becomes

No other parameter is set. In particular `temperature` and `max_tokens`
are left at their defaults in all four settings, so the settings differ
in reasoning only.

Requests go one at a time, so the "off" numbers are also the latency
baseline for experiment E. Settings are interleaved per prompt (all four
for prompt 1, then all four for prompt 2, ...), so a slow minute at the
provider affects every setting equally instead of one.

Usage:
    python loadtest/discovery/b_reasoning.py --dry-run           # show the plan; no requests
    python loadtest/discovery/b_reasoning.py --count 1           # pilot: first prompt only (4 requests)
    python loadtest/discovery/b_reasoning.py --start 1           # the other 19 prompts (76 requests)

Analyze the saved runs with loadtest/discovery/b_analyze.py.
"""

import argparse
import asyncio

from common import chat, chat_outcome, load_prompts, load_settings, make_client, run_metadata, save_results

# All 8 recommendation prompts, because brand choice and order matter most
# there, plus 4 from each other category.
PROMPT_IDS = [
    "rec-01", "rec-02", "rec-03", "rec-04", "rec-05", "rec-06", "rec-07", "rec-08",
    "cmp-01", "cmp-02", "cmp-05", "cmp-07",
    "fact-01", "fact-03", "fact-05", "fact-08",
    "open-01", "open-02", "open-04", "open-07",
]

SETTINGS = {
    "off": {},
    "budget_1024": {"reasoning": {"max_tokens": 1024}},
    "budget_4096": {"reasoning": {"max_tokens": 4096}},
    "effort_high": {"reasoning": {"effort": "high"}},
}


def describe(result: dict) -> str:
    o = chat_outcome(result)
    if not o["ok"]:
        detail = o.get("error") or result.get("error") or str(result.get("body"))[:200]
        return f"{result['latency_s']:>6.2f}s  FAILED {o['failure']}: {str(detail)[:300]}"
    return (
        f"{result['latency_s']:>6.2f}s  in={o['prompt_tokens']:>3} out={o['completion_tokens']:>4} "
        f"reasoning={o['reasoning_tokens']:>4}  cost=${o['cost_usd']:.6f}  finish={o['finish_reason']}"
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--start", type=int, default=0, help="index of the first prompt to send")
    parser.add_argument("--count", type=int, default=None, help="number of prompts to send (default: the rest)")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and send nothing")
    args = parser.parse_args()

    prompt_set = load_prompts()
    by_id = {p["id"]: p for p in prompt_set["prompts"]}
    end = None if args.count is None else args.start + args.count
    chosen = [by_id[i] for i in PROMPT_IDS[args.start:end]]
    total = len(chosen) * len(SETTINGS)

    if args.dry_run:
        settings = load_settings(require_key=False)
        print(f"Would send {total} request(s) to {settings.model}, one at a time:")
        print(f"  {len(chosen)} prompt(s): {[p['id'] for p in chosen]}")
        for name, params in SETTINGS.items():
            print(f"  setting {name}: {params or 'no parameters'}")
        return

    settings = load_settings()
    meta = run_metadata(settings, "b_reasoning", {"prompt_ids": [p["id"] for p in chosen], "settings": SETTINGS})
    results, spent = [], 0.0
    try:
        async with make_client(settings) as client:
            for p in chosen:
                for name, params in SETTINGS.items():
                    result = await chat(client, settings.model, prompt_set["system_prompt"], p["question"], **params)
                    result["prompt_id"], result["setting"] = p["id"], name
                    results.append(result)
                    spent += chat_outcome(result).get("cost_usd") or 0.0
                    print(f"{p['id']:<8} {name:<12} {describe(result)}", flush=True)
    finally:
        # Save whatever was collected, even if the run is interrupted: paid-for
        # responses should never be lost.
        path = save_results("b_reasoning", {"meta": meta, "results": results})
        print(f"{len(results)}/{total} requests, ${spent:.4f} spent (summed from responses). Saved to {path}")


if __name__ == "__main__":
    asyncio.run(main())

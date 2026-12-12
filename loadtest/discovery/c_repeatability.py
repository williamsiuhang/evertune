"""Experiment C: repeatability across temperatures (issue #2, section C).

Asks the same 5 prompts 8 times each at temperatures 0, 0.7 and 1.0, with
reasoning off (experiment B's recommendation), to measure how much the
answers and the brands mentioned vary between identical requests.

Requests go one at a time. Runs are interleaved (run 1 of every prompt and
temperature, then run 2, ...), so repeats of the same request are spread
over the whole run and not sent back to back.

Usage:
    python loadtest/discovery/c_repeatability.py --dry-run   # show the plan; no requests
    python loadtest/discovery/c_repeatability.py             # 120 requests (ask the owner first)

Analyze the saved runs with loadtest/discovery/c_analyze.py.
"""

import argparse
import asyncio

from common import chat, chat_outcome, load_prompts, load_settings, make_client, run_metadata, save_results

# Chosen from experiment B's results: rec-01 gave the same top three brands at
# every setting and rec-02 gave different ones, so they bracket the range;
# rec-05 and open-07 each produced a doubtful brand name; fact-03 is a
# brand-fact question, where the brand is given and competitors are optional.
PROMPT_IDS = ["rec-01", "rec-02", "rec-05", "open-07", "fact-03"]
TEMPERATURES = [0, 0.7, 1.0]
RUNS = 8


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--runs", type=int, default=RUNS, help="repeats per prompt and temperature")
    parser.add_argument("--dry-run", action="store_true", help="print the plan and send nothing")
    args = parser.parse_args()

    prompt_set = load_prompts()
    by_id = {p["id"]: p for p in prompt_set["prompts"]}
    chosen = [by_id[i] for i in PROMPT_IDS]
    total = len(chosen) * len(TEMPERATURES) * args.runs

    if args.dry_run:
        settings = load_settings(require_key=False)
        print(f"Would send {total} request(s) to {settings.model}, one at a time, reasoning off:")
        print(f"  {len(chosen)} prompts {PROMPT_IDS} x {args.runs} runs x temperatures {TEMPERATURES}")
        return

    settings = load_settings()
    meta = run_metadata(settings, "c_repeatability",
                        {"prompt_ids": PROMPT_IDS, "temperatures": TEMPERATURES, "runs": args.runs})
    results, spent = [], 0.0
    try:
        async with make_client(settings) as client:
            for run in range(args.runs):
                for p in chosen:
                    for temperature in TEMPERATURES:
                        result = await chat(client, settings.model, prompt_set["system_prompt"], p["question"],
                                            temperature=temperature)
                        result.update(prompt_id=p["id"], temperature=temperature, run=run)
                        results.append(result)
                        o = chat_outcome(result)
                        spent += o.get("cost_usd") or 0.0
                        status = f"out={o['completion_tokens']}" if o["ok"] else f"FAILED {o['failure']}"
                        print(f"run {run} {p['id']:<8} t={temperature:<4} {result['latency_s']:>6.2f}s  {status}", flush=True)
    finally:
        # Save whatever was collected, even if the run is interrupted.
        path = save_results("c_repeatability", {"meta": meta, "results": results})
        print(f"{len(results)}/{total} requests, ${spent:.4f} spent (summed from responses). Saved to {path}")


if __name__ == "__main__":
    asyncio.run(main())

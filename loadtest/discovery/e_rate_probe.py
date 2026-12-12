"""Experiment E: rate-limit probe (issue #2, section E).

Sends requests at a fixed rate for a fixed window, then at a higher rate,
to find where latency or errors start to change.

Open-loop on purpose: request i is sent at second i / rate whether or not
earlier requests have finished. A closed loop (N workers, each waiting for
its answer) slows itself down when the server slows down and so hides the
very effect being measured. A rate limit also counts requests per unit of
time, not requests in flight.

Steps: 2, 8 and 32 requests per second, 20 seconds each, with a pause in
between. The run stops after the first step in which more than 10% of
requests fail, and then sends a slow recovery probe (1 per second for 15
seconds) to see how quickly service returns.

Requests are made cheap: a system prompt asks for at most 30 words of
plain text and max_tokens is 60, so each costs about $0.0003. Rejected
requests are expected to cost nothing; the summary checks that.

Usage:
    python loadtest/discovery/e_rate_probe.py --dry-run          # show the plan; no requests
    python loadtest/discovery/e_rate_probe.py                    # up to 840 requests (ask the owner first)
    python loadtest/discovery/e_rate_probe.py --rates 2 --window 5   # a small trial
"""

import argparse
import asyncio
import statistics
import time
from collections import Counter

import httpx

from common import call, chat_outcome, load_prompts, load_settings, run_metadata, save_results

SYSTEM_PROMPT = "Answer in plain text with no Markdown, in at most 30 words."
MAX_TOKENS = 60          # room for 30 words; a cut-off answer still counts as served
RATES = [2, 8, 32]       # requests per second; each step is four times the last
WINDOW_S = 20
PAUSE_S = 10             # between steps, so one step's backlog does not leak into the next
FAILURE_STOP_SHARE = 0.10
REQUEST_CAP = 900        # owner-approved ceiling for the whole run
RECOVERY_RATE, RECOVERY_S = 1, 15


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q / 100))]


async def one(client, body: dict, step: str, index: int, scheduled: float, t0: float, in_flight: list) -> dict:
    sent = time.perf_counter() - t0
    in_flight[0] += 1
    peak = in_flight[0]
    try:
        result = await call(client, "POST", "/chat/completions", body)
    finally:
        in_flight[0] -= 1
    outcome = chat_outcome(result)
    served = "status" in outcome and outcome["status"] == 200 and not outcome.get("error")
    return {
        "step": step, "index": index, "scheduled_s": round(scheduled, 3), "sent_s": round(sent, 3),
        "in_flight_at_send": peak, "latency_s": result["latency_s"], "status": outcome.get("status"),
        "served": served, "failure": None if served else outcome["failure"],
        "finish_reason": outcome.get("finish_reason"), "provider": outcome.get("provider"),
        "prompt_tokens": outcome.get("prompt_tokens"), "completion_tokens": outcome.get("completion_tokens"),
        "cost_usd": outcome.get("cost_usd"), "headers": result.get("headers"),
        # Keep the full body only for failures; served answers are not the point here.
        "error_body": None if served else (result.get("body") or result.get("error")),
    }


async def run_step(client, model: str, questions: list[str], name: str, rate: float, window_s: float, offset: int) -> list[dict]:
    """Send rate * window_s requests on a fixed schedule and wait for all of them."""
    count = int(rate * window_s)
    t0 = time.perf_counter()
    in_flight, tasks = [0], []
    for i in range(count):
        scheduled = i / rate
        delay = scheduled - (time.perf_counter() - t0)
        if delay > 0:
            await asyncio.sleep(delay)
        body = {"model": model, "max_tokens": MAX_TOKENS,
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": questions[(offset + i) % len(questions)]}]}
        tasks.append(asyncio.create_task(one(client, body, name, i, scheduled, t0, in_flight)))
    rows = await asyncio.gather(*tasks)
    duration = time.perf_counter() - t0
    for row in rows:
        row["step_duration_s"] = round(duration, 2)
    return list(rows)


def summarize(name: str, rate: float, rows: list[dict]) -> float:
    served = [r for r in rows if r["served"]]
    failures = Counter(r["failure"] for r in rows if not r["served"])
    lat = [r["latency_s"] for r in served] or [0.0]
    send_lag = max(r["sent_s"] - r["scheduled_s"] for r in rows)
    cost = sum(r["cost_usd"] or 0 for r in rows)
    failed_cost = sum(r["cost_usd"] or 0 for r in rows if not r["served"])
    print(f"{name:<9} target {rate:>4}/s  sent {len(rows):>4}  served {len(served):>4}  failed {len(rows) - len(served):>4} "
          f"{dict(failures) or ''}")
    print(f"          latency p50 {statistics.median(lat):.2f}s  p95 {percentile(lat, 95):.2f}s  p99 {percentile(lat, 99):.2f}s  "
          f"max {max(lat):.2f}s | peak in flight {max(r['in_flight_at_send'] for r in rows)} | "
          f"worst send delay {send_lag * 1000:.0f} ms | served/s {len(served) / rows[0]['step_duration_s']:.1f} | "
          f"cost ${cost:.4f} (failed requests ${failed_cost:.4f})", flush=True)
    return (len(rows) - len(served)) / len(rows)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--rates", type=float, nargs="+", default=RATES)
    parser.add_argument("--window", type=float, default=WINDOW_S)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    planned = [int(r * args.window) for r in args.rates]
    if sum(planned) > REQUEST_CAP:
        raise SystemExit(f"Plan needs {sum(planned)} requests, over the cap of {REQUEST_CAP}.")
    settings = load_settings(require_key=not args.dry_run)
    if args.dry_run:
        print(f"Would send up to {sum(planned)} request(s) to {settings.model}:")
        for rate, n in zip(args.rates, planned):
            print(f"  {rate:g}/s for {args.window:g}s = {n} requests")
        print(f"  stop after a step with more than {FAILURE_STOP_SHARE:.0%} failures, then {RECOVERY_RATE}/s for {RECOVERY_S}s")
        print(f"  system prompt {SYSTEM_PROMPT!r}, max_tokens {MAX_TOKENS}")
        return

    questions = [p["question"] for p in load_prompts()["prompts"]]
    meta = run_metadata(settings, "e_rate_probe", {
        "rates": args.rates, "window_s": args.window, "pause_s": PAUSE_S, "system_prompt": SYSTEM_PROMPT,
        "max_tokens": MAX_TOKENS, "failure_stop_share": FAILURE_STOP_SHARE})
    rows, offset = [], 0
    # One connection per in-flight request, with room to spare, so requests
    # never queue inside the client and inflate the measured latency.
    limits = httpx.Limits(max_connections=1000, max_keepalive_connections=1000)
    try:
        async with httpx.AsyncClient(base_url=settings.base_url, timeout=60, limits=limits,
                                     headers={"Authorization": f"Bearer {settings.api_key}"}) as client:
            for rate in args.rates:
                step = await run_step(client, settings.model, questions, f"{rate:g}/s", rate, args.window, offset)
                rows += step
                offset += len(step)
                if summarize(f"{rate:g}/s", rate, step) > FAILURE_STOP_SHARE:
                    print("More than 10% failed: stopping the ramp and probing recovery.")
                    step = await run_step(client, settings.model, questions, "recovery", RECOVERY_RATE, RECOVERY_S, offset)
                    rows += step
                    summarize("recovery", RECOVERY_RATE, step)
                    break
                await asyncio.sleep(PAUSE_S)
    finally:
        path = save_results("e_rate_probe", {"meta": meta, "results": rows})
        print(f"{len(rows)} requests, ${sum(r['cost_usd'] or 0 for r in rows):.4f} spent. Saved to {path}")


if __name__ == "__main__":
    asyncio.run(main())

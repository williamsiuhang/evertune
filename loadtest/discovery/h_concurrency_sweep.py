"""Experiment H: closed-loop concurrency sweep with default-length answers (issue #2).

(Named H because, in issue #2, F is the phase 0 summary and G the blocked
cross-model comparison.)

Question: how many requests can be in flight at once, with answers of the
default length, before errors or latency change? That is the number
`parallelism()` has to return.

Closed loop on purpose, unlike experiment E. Each step starts N workers;
a worker sends a request, waits for the answer and sends the next, until
the step's time is up. That is how a caller most likely uses
`parallelism()`: a pool of that size draining a batch. E's open loop asked
a different question (what the server does at a fixed request rate).

Plan: parallelism 16, 32, 64, 128 for 120 s each, then a 300 s soak at 32.
Requests use the shared system prompt, temperature 1.0, max_tokens 1024,
reasoning off and no retries, so the error rate reported is pre-retry.
The workload is 20 prompts in rotation: 8 recommendation and 8 open
(unaided) plus 4 brand-fact (aided).

Stop rules, enforced in code:
  1. Spend cap (default $20). Workers stop sending once the money spent
     plus the worst case for everything still in flight reaches the cap.
  2. After a step, the ramp stops if more than 5% of requests failed or
     p95 latency is over twice the first step's. After an error stop, a
     30 s probe at parallelism 4 records whether service comes back.
  3. Within a step, a worker waits 1 s after a failed request, and the
     step is abandoned if over half of its first 100+ requests failed.
     Without this a closed loop turns fast 429s into a request storm.
The soak runs only at a parallelism the sweep showed to be clean.

Usage:
    python loadtest/discovery/h_concurrency_sweep.py --dry-run                              # plan and cost; no requests
    python loadtest/discovery/h_concurrency_sweep.py --steps 4 --step-seconds 10 --no-soak  # tiny trial, about $0.02
    caffeinate -i python loadtest/discovery/h_concurrency_sweep.py                          # full run (ask the owner first)
"""

import argparse
import asyncio
import itertools
import json
import statistics
import time
from collections import Counter

import httpx

import common
from common import call, chat_outcome, load_prompts, load_settings, run_metadata, save_results

STEPS = [16, 32, 64, 128]      # powers of two; 128 clean covers the Together value of 100
STEP_S = 120                   # two full minutes, so a per-minute quota has time to show
PAUSE_S = 15                   # between steps, so one step's load does not leak into the next
SOAK_PARALLELISM, SOAK_S = 32, 300
RECOVERY_PARALLELISM, RECOVERY_S = 4, 30
TEMPERATURE = 1.0              # Claude's default; what a consumer chat samples at
MAX_TOKENS = 1024              # longest phase 0 answer was 403 tokens (docs/findings.md)
TIMEOUT_S = 60
SLOW_S = 30                    # the client timeout proposed for the provider
ERROR_STOP_SHARE = 0.05
P95_STOP_RATIO = 2.0
SPEND_CAP_USD = 20.0
MIN_LEFT_USD = 10.0            # the owner wants $5-10 kept for manual runs
FAILURE_WAIT_S = 1.0
ABANDON_AFTER, ABANDON_SHARE = 100, 0.5
PROGRESS_S = 15

# Planning figures from phase 0 (140 default-length requests): used by --dry-run only.
EST_LATENCY_S, EST_OUTPUT_TOKENS, EST_COST_USD = 3.8, 325, 0.0017
# Worst case for one request: about 60 input tokens at $1/M plus MAX_TOKENS output at $5/M.
WORST_COST_USD = (60 * 1 + MAX_TOKENS * 5) / 1_000_000
FACT_IDS = ("fact-01", "fact-03", "fact-05", "fact-08")   # the four used in experiment B
SCRUBBED_KEYS = {"user_id"}   # error bodies carry Evertune's OpenRouter organization ID here


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q / 100))]


def scrub(value):
    """Remove account identifiers from an error body before it is saved."""
    if isinstance(value, dict):
        return {k: "<redacted>" if k in SCRUBBED_KEYS else scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value]
    return value


def workload(prompts: list[dict]) -> list[dict]:
    return [p for p in prompts if p["id"].startswith(("rec-", "open-")) or p["id"] in FACT_IDS]


def classify(result: dict, outcome: dict) -> str | None:
    """None for a complete answer; otherwise a label such as `http:429:upstream_provider_shared_pool`."""
    failure = outcome["failure"]
    if failure is None and outcome["finish_reason"] != "stop":
        failure = f"finish:{outcome['finish_reason']}"
    body = result.get("body")
    error = body.get("error") if isinstance(body, dict) else None
    source = ((error or {}).get("metadata") or {}).get("limit_source") if isinstance(error, dict) else None
    return f"{failure}:{source}" if failure and source else failure


class Run:
    """State shared by every worker in the run."""

    def __init__(self, client: httpx.AsyncClient, model: str, system_prompt: str, prompts: list[dict], spend_cap: float):
        self.client, self.model, self.system_prompt, self.prompts = client, model, system_prompt, prompts
        self.spend_cap = spend_cap
        self.rows: list[dict] = []      # appended as requests finish, so an interrupted run keeps them
        self.answers: list[dict] = []
        self.spend = 0.0                # summed from usage.cost; GET /key lags by 30-45 s
        self.unbilled_guess = 0.0       # worst case for timeouts, whose cost the response never reports
        self.in_flight = 0
        self.capped = False
        self._next = itertools.count()  # one rotation across all steps, so every step sees the same mix

    def may_send(self) -> bool:
        committed = self.spend + self.unbilled_guess + (self.in_flight + 1) * WORST_COST_USD
        if committed >= self.spend_cap:
            self.capped = True
        return not self.capped

    def next_prompt(self) -> dict:
        return self.prompts[next(self._next) % len(self.prompts)]


async def send_one(run: Run, step: str, parallelism: int, worker: int, t0: float) -> dict:
    prompt = run.next_prompt()
    body = {"model": run.model, "temperature": TEMPERATURE, "max_tokens": MAX_TOKENS,
            "messages": [{"role": "system", "content": run.system_prompt},
                         {"role": "user", "content": prompt["question"]}]}
    sent = time.perf_counter() - t0
    run.in_flight += 1
    in_flight_at_send = run.in_flight
    try:
        result = await call(run.client, "POST", "/chat/completions", body)
    finally:
        run.in_flight -= 1
    outcome = chat_outcome(result)
    failure = classify(result, outcome)
    cost = outcome.get("cost_usd")
    if cost is not None:
        run.spend += cost
    elif "error" in result or outcome.get("status") == 200:
        run.unbilled_guess += WORST_COST_USD   # a timeout is still billed for what was generated (experiment D)
    row = {
        "step": step, "parallelism": parallelism, "worker": worker, "sent_s": round(sent, 3),
        "in_flight_at_send": in_flight_at_send, "latency_s": result["latency_s"], "status": outcome.get("status"),
        "failure": failure, "finish_reason": outcome.get("finish_reason"),
        "native_finish_reason": outcome.get("native_finish_reason"), "provider": outcome.get("provider"),
        "prompt_id": prompt["id"], "prompt_tokens": outcome.get("prompt_tokens"),
        "completion_tokens": outcome.get("completion_tokens"), "cost_usd": cost, "headers": result.get("headers") or None,
        # The body is kept for failures only; answers go to the separate answers file.
        "error_body": scrub(result.get("body") or result.get("error")) if failure else None,
    }
    run.rows.append(row)
    if outcome.get("text"):
        run.answers.append({"step": step, "prompt_id": prompt["id"], "finish_reason": outcome.get("finish_reason"),
                            "text": outcome["text"]})
    return row


async def run_step(run: Run, name: str, parallelism: int, seconds: float) -> dict:
    """Run one closed-loop step, wait for in-flight requests to finish, and return its summary."""
    t0 = time.perf_counter()
    deadline = t0 + seconds
    first = len(run.rows)
    abandoned = False

    async def worker(index: int) -> None:
        nonlocal abandoned
        while time.perf_counter() < deadline and not abandoned and run.may_send():
            row = await send_one(run, name, parallelism, index, t0)
            if row["failure"] and not row["failure"].startswith("finish:"):
                done = run.rows[first:]
                failed = sum(1 for r in done if r["failure"] and not r["failure"].startswith("finish:"))
                if len(done) >= ABANDON_AFTER and failed / len(done) > ABANDON_SHARE:
                    abandoned = True
                await asyncio.sleep(FAILURE_WAIT_S)

    async def progress() -> None:
        while True:
            await asyncio.sleep(PROGRESS_S)
            done = run.rows[first:]
            print(f"  [{name} {time.perf_counter() - t0:4.0f}s] answered {len(done)}, failed "
                  f"{sum(1 for r in done if r['failure'])}, in flight {run.in_flight}, run spend ${run.spend:.2f}", flush=True)

    ticker = asyncio.create_task(progress())
    try:
        await asyncio.gather(*(worker(i) for i in range(parallelism)))
    finally:
        ticker.cancel()
    summary = summarize(name, parallelism, seconds, time.perf_counter() - t0, run.rows[first:])
    summary["abandoned"] = abandoned
    return summary


def summarize(name: str, parallelism: int, seconds: float, duration: float, rows: list[dict]) -> dict:
    ok = [r for r in rows if r["failure"] is None]
    failures = Counter(r["failure"] for r in rows if r["failure"])
    # A truncated answer says something about max_tokens, not about load, so it does not count toward the stop rule.
    load_failures = sum(n for label, n in failures.items() if not label.startswith("finish:"))
    latencies = [r["latency_s"] for r in ok] or [0.0]
    in_window = [r for r in rows if r["sent_s"] + r["latency_s"] <= seconds]
    edge = min(30.0, seconds / 4)
    head = [r["latency_s"] for r in ok if r["sent_s"] < edge]
    tail = [r["latency_s"] for r in ok if r["sent_s"] >= seconds - edge]
    summary = {
        "step": name, "parallelism": parallelism, "send_window_s": seconds, "duration_s": round(duration, 2),
        "sent": len(rows), "ok": len(ok), "failures": dict(failures),
        "error_rate": round(load_failures / len(rows), 4) if rows else 0.0,
        "p50_s": round(statistics.median(latencies), 3), "p95_s": round(percentile(latencies, 95), 3),
        "p99_s": round(percentile(latencies, 99), 3), "max_s": round(max(latencies), 3),
        "answers_per_s_window": round(sum(1 for r in in_window if r["failure"] is None) / seconds, 2),
        "answers_per_s_with_drain": round(len(ok) / duration, 2),
        "output_tokens_per_min": round(sum(r["completion_tokens"] or 0 for r in in_window) / seconds * 60),
        "cost_usd": round(sum(r["cost_usd"] or 0 for r in rows), 4),
        "providers": sorted({r["provider"] for r in rows if r["provider"]}),
        "peak_in_flight": max((r["in_flight_at_send"] for r in rows), default=0),
        "over_30s": sum(1 for r in rows if r["latency_s"] > SLOW_S),
        "drift_p50_first_s": round(statistics.median(head), 3) if head else None,
        "drift_p50_last_s": round(statistics.median(tail), 3) if tail else None,
    }
    s = summary
    print(f"{name:<10} parallelism {parallelism:>3}  sent {s['sent']:>5}  ok {s['ok']:>5}  failures {s['failures'] or 'none'}")
    print(f"           latency p50 {s['p50_s']:.2f}s  p95 {s['p95_s']:.2f}s  p99 {s['p99_s']:.2f}s  max {s['max_s']:.2f}s | "
          f"p50 first/last {edge:.0f}s: {s['drift_p50_first_s']} / {s['drift_p50_last_s']} | over {SLOW_S}s: {s['over_30s']}")
    print(f"           answers/s {s['answers_per_s_window']} (with drain {s['answers_per_s_with_drain']}) | "
          f"output tokens/min {s['output_tokens_per_min']:,} | peak in flight {s['peak_in_flight']} | "
          f"cost ${s['cost_usd']:.2f} | providers {s['providers']}", flush=True)
    return summary


async def execute(run: Run, args) -> dict:
    """Run the sweep, then the soak, applying the stop rules. Returns {"summaries", "stop_reason"}."""
    outcome = {"summaries": [], "stop_reason": None}
    baseline_p95, highest_clean = None, 0
    for parallelism in args.steps:
        if outcome["summaries"]:
            await asyncio.sleep(args.pause)
        summary = await run_step(run, f"sweep-{parallelism}", parallelism, args.step_seconds)
        outcome["summaries"].append(summary)
        if run.capped:
            outcome["stop_reason"] = f"spend cap of ${run.spend_cap:.2f} reached during sweep-{parallelism}"
            break
        if summary["error_rate"] > ERROR_STOP_SHARE:
            outcome["stop_reason"] = f"{summary['error_rate']:.1%} of requests failed at parallelism {parallelism}"
            print(f"Stopping the ramp: {outcome['stop_reason']}. Probing recovery.")
            await asyncio.sleep(args.pause)
            outcome["summaries"].append(await run_step(run, "recovery", RECOVERY_PARALLELISM, args.recovery_seconds))
            break
        if baseline_p95 is None:
            baseline_p95 = summary["p95_s"]
        elif summary["p95_s"] > P95_STOP_RATIO * baseline_p95:
            outcome["stop_reason"] = (f"p95 latency {summary['p95_s']:.2f}s at parallelism {parallelism} is over "
                                      f"{P95_STOP_RATIO:g}x the first step's {baseline_p95:.2f}s")
            print(f"Stopping the ramp: {outcome['stop_reason']}.")
            break
        highest_clean = parallelism
    outcome["highest_clean_parallelism"] = highest_clean
    if args.no_soak or run.capped:
        return outcome
    if args.soak_parallelism > highest_clean:
        print(f"Skipping the soak: parallelism {args.soak_parallelism} was not shown clean (highest clean: {highest_clean}).")
        return outcome
    await asyncio.sleep(args.pause)
    outcome["summaries"].append(await run_step(run, "soak", args.soak_parallelism, args.soak_seconds))
    if run.capped:
        outcome["stop_reason"] = f"spend cap of ${run.spend_cap:.2f} reached during the soak"
    return outcome


async def allowance_left(client: httpx.AsyncClient) -> float | None:
    """The key's remaining allowance from GET /key, or None if it cannot be read."""
    result = await call(client, "GET", "/key")
    body = result.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    return data.get("limit_remaining") if isinstance(data, dict) else None


def print_plan(args, model: str) -> None:
    plan = [(f"sweep-{p}", p, args.step_seconds) for p in args.steps]
    if not args.no_soak:
        plan.append(("soak", args.soak_parallelism, args.soak_seconds))
    print(f"Would send to {model}: temperature {TEMPERATURE}, max_tokens {MAX_TOKENS}, reasoning off, no retries.")
    print(f"{'step':<11}{'parallelism':>12}{'answers/s':>11}{'output tokens/min':>19}{'requests':>10}{'cost':>8}")
    total_n = total_cost = 0.0
    for name, parallelism, seconds in plan:
        rate = parallelism / EST_LATENCY_S
        n = rate * seconds + parallelism   # requests still in flight at the deadline finish too
        total_n, total_cost = total_n + n, total_cost + n * EST_COST_USD
        print(f"{name:<11}{parallelism:>12}{rate:>11.1f}{rate * EST_OUTPUT_TOKENS * 60:>19,.0f}{n:>10,.0f}{n * EST_COST_USD:>8.2f}")
    print(f"{'total':<11}{'':>42}{total_n:>10,.0f}{total_cost:>8.2f}")
    print(f"Estimates assume {EST_LATENCY_S}s and ${EST_COST_USD} per answer (phase 0). Hard spend cap ${args.spend_cap:.2f}; "
          f"the run refuses to start unless ${args.min_left:.2f} would be left after the cap.")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--steps", type=int, nargs="+", default=STEPS, help="parallelism of each sweep step")
    parser.add_argument("--step-seconds", type=float, default=STEP_S)
    parser.add_argument("--no-soak", action="store_true")
    parser.add_argument("--soak-parallelism", type=int, default=SOAK_PARALLELISM)
    parser.add_argument("--soak-seconds", type=float, default=SOAK_S)
    parser.add_argument("--spend-cap", type=float, default=SPEND_CAP_USD, help="hard stop for this run, in dollars")
    parser.add_argument("--min-left", type=float, default=MIN_LEFT_USD, help="allowance that must remain after the cap")
    parser.add_argument("--pause", type=float, default=PAUSE_S)
    parser.add_argument("--recovery-seconds", type=float, default=RECOVERY_S)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


async def main(argv=None, transport: httpx.AsyncBaseTransport | None = None) -> None:
    """`transport` lets an offline check substitute a fake server; real runs leave it unset."""
    args = parse_args(argv)
    settings = load_settings(require_key=not args.dry_run)
    if args.dry_run:
        print_plan(args, settings.model)
        return
    prompts = load_prompts()
    most = max(args.steps + [args.soak_parallelism, RECOVERY_PARALLELISM])
    # One connection per in-flight request with a margin, so requests never queue inside the client.
    limits = httpx.Limits(max_connections=most + 32, max_keepalive_connections=most + 32)
    meta = run_metadata(settings, "h_concurrency_sweep", {
        "steps": args.steps, "step_seconds": args.step_seconds, "soak": None if args.no_soak else
        {"parallelism": args.soak_parallelism, "seconds": args.soak_seconds}, "pause_s": args.pause,
        "temperature": TEMPERATURE, "max_tokens": MAX_TOKENS, "timeout_s": TIMEOUT_S, "spend_cap_usd": args.spend_cap,
        "prompt_ids": [p["id"] for p in workload(prompts["prompts"])], "system_prompt": prompts["system_prompt"]})
    async with httpx.AsyncClient(base_url=settings.base_url, timeout=TIMEOUT_S, limits=limits, transport=transport,
                                 headers={"Authorization": f"Bearer {settings.api_key}"}) as client:
        left = await allowance_left(client)
        if left is None or left - args.spend_cap < args.min_left:
            raise SystemExit(f"Not starting: allowance left is {left}, the cap is ${args.spend_cap:.2f} and "
                             f"${args.min_left:.2f} must remain. Lower --spend-cap.")
        print(f"Allowance left ${left:.2f}; this run stops at ${args.spend_cap:.2f}.", flush=True)
        meta["allowance_left_before_usd"] = left
        run = Run(client, settings.model, prompts["system_prompt"], workload(prompts["prompts"]), args.spend_cap)
        outcome = {"summaries": [], "stop_reason": "interrupted"}
        try:
            outcome = await execute(run, args)
        finally:
            # Runs on Ctrl-C too, so an interrupted run still saves what it measured.
            path = save_results("h_concurrency_sweep", {"meta": meta, **outcome, "spend_usd": round(run.spend, 4),
                                                        "unbilled_guess_usd": round(run.unbilled_guess, 4), "results": run.rows})
            answers = path.with_name(path.name.replace("h_concurrency_sweep", "h_answers")).with_suffix(".jsonl")
            answers.write_text("".join(json.dumps(a) + "\n" for a in run.answers))
            print(f"{len(run.rows)} requests, ${run.spend:.2f} spent (plus at most ${run.unbilled_guess:.2f} for timeouts). "
                  f"Stopped early: {outcome['stop_reason'] or 'no'}.\nSaved {path}\nAnswers {answers}")


if __name__ == "__main__":
    asyncio.run(main())

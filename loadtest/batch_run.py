"""Load-test scenario: an Evertune-shaped batch through the service's batch route.

Workload: every prompt in loadtest/prompts.json asked --samples times in one
batch, at temperature 1.0 with default-length answers, plus one chat request
every 30 s to see what a person would wait while the batch runs.

Recorded: per-call latency, result, tokens and cost from the usage records in
Postgres; in-flight calls, CPU and memory from Prometheus.

Written to loadtest/results/: batch_run_<time>.json (summary, per-call rows,
time series) and batch_answers_<time>.jsonl (the answer texts; not committed).

This sends real, paid traffic unless the service is pointed at the fake
provider. Ask the owner before running it (AGENTS.md, section 6).

    python loadtest/batch_run.py --samples 100            # prints the size and stops
    python loadtest/batch_run.py --samples 100 --confirm  # runs it
"""
import argparse
import asyncio
import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
import httpx

HERE = Path(__file__).resolve().parent
COST_PER_REQUEST = 0.0016   # measured: 8,032 default-length answers cost $12.60 (docs/findings.md, H)
CHAT_EVERY_S = 30
SERIES = {                  # Prometheus queries sampled over the run
    "in_flight": "llm_in_flight",
    "cpu_cores": "rate(process_cpu_seconds_total[30s])",
    "memory_bytes": "process_resident_memory_bytes",
}


def percentile(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(q * len(values)))], 3) if values else None


async def chat_pings(client, headers, pings, stop):
    """One short chat request every CHAT_EVERY_S until the batch is done."""
    body = {"messages": [{"role": "system", "content": "Answer in one sentence."}, {"role": "user", "content": "What does HubSpot do?"}]}
    while not stop.is_set():
        started = time.perf_counter()
        try:
            status = (await client.post("/v1/chat/completions", headers=headers, json=body)).status_code
        except httpx.HTTPError as error:
            status = type(error).__name__
        pings.append({"at": round(time.time(), 1), "status": status, "seconds": round(time.perf_counter() - started, 3)})
        try:
            await asyncio.wait_for(stop.wait(), CHAT_EVERY_S)
        except asyncio.TimeoutError:
            pass


async def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--samples", type=int, default=100, help="times each prompt is asked")
    parser.add_argument("--prompts", type=int, default=50, help="how many of the prompts to use")
    parser.add_argument("--service", default="http://localhost:8000")
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--database", default="postgresql://llm:llm@localhost:5433/llm")
    parser.add_argument("--confirm", action="store_true", help="send the traffic")
    args = parser.parse_args()

    workload = json.loads((HERE / "prompts.json").read_text())
    prompts = workload["prompts"][:args.prompts]
    total = len(prompts) * args.samples
    print(f"{len(prompts)} prompts x {args.samples} samples = {total} requests through {args.service}; "
          f"about ${total * COST_PER_REQUEST:.2f} if the provider is the real one")
    if not args.confirm:
        print("Nothing sent. Add --confirm to run.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    project = f"loadtest-{stamp}"            # the bearer token doubles as the project name
    headers = {"Authorization": f"Bearer {project}"}
    async with httpx.AsyncClient(base_url=args.service, timeout=120) as client:
        model = (await client.get("/v1/models")).json()["data"][0]["id"]
        limits = {line.split()[0]: float(line.split()[1]) for line in (await client.get("/metrics")).text.splitlines()
                  if line.startswith(("llm_parallelism ", "llm_chat_reserved "))}
        started = time.time()
        created = await client.post("/v1/batches", headers=headers, json={
            "prompts": prompts, "samples": args.samples, "system_prompt": workload["system_prompt"], "temperature": 1.0})
        created.raise_for_status()
        pings, stop = [], asyncio.Event()
        pinger = asyncio.create_task(chat_pings(client, headers, pings, stop))
        while True:
            await asyncio.sleep(10)
            batch = (await client.get(f"/v1/batches/{created.json()['id']}")).json()
            print(f"  {time.time() - started:5.0f} s  {batch['completed']} completed, {batch['failed']} failed of {total}", flush=True)
            if batch["status"] == "done":
                break
        ended = time.time()
        stop.set()
        await pinger

    database = await asyncpg.connect(args.database)
    calls = [dict(row) for row in await database.fetch(
        "SELECT extract(epoch FROM created_at)::float AS at, client_type, input_tokens, output_tokens,"
        " cost_usd::float AS cost_usd, latency_s::float AS latency_s, result FROM usage_records WHERE project = $1 ORDER BY id", project)]
    await database.close()

    await asyncio.sleep(6)   # let Prometheus make its last scrape
    series = {}
    async with httpx.AsyncClient(base_url=args.prometheus, timeout=30) as prometheus:
        for name, query in SERIES.items():
            result = (await prometheus.get("/api/v1/query_range", params={
                "query": query, "start": started - 15, "end": ended + 5, "step": 5})).json()["data"]["result"]
            series[name] = [[float(at), float(value)] for at, value in result[0]["values"]] if result else []

    batch_calls = [call for call in calls if call["client_type"] == "batch"]
    answered = [call["latency_s"] for call in batch_calls if call["result"] == "ok"]
    seconds = ended - started
    summary = {
        "run": stamp, "project": project, "model": model, "service": args.service,
        "parallelism": limits.get("llm_parallelism"), "chat_reserved": limits.get("llm_chat_reserved"),
        "prompts": len(prompts), "samples": args.samples, "requests": total,
        "completed": batch["completed"], "failed": batch["failed"],
        "failures": dict(Counter(row["error"] for row in batch["results"] if "error" in row)),
        "seconds": round(seconds, 1), "answers_per_second": round(batch["completed"] / seconds, 2),
        "provider_calls": len(batch_calls), "calls_by_result": dict(Counter(call["result"] for call in batch_calls)),
        "latency_s": {"p50": percentile(answered, 0.50), "p95": percentile(answered, 0.95),
                      "p99": percentile(answered, 0.99), "max": percentile(answered, 1.0)},
        "input_tokens": sum(call["input_tokens"] for call in batch_calls),
        "output_tokens": sum(call["output_tokens"] for call in batch_calls),
        "answers_at_the_1024_token_limit": sum(call["output_tokens"] >= 1024 for call in batch_calls),
        "cost_usd_computed": round(sum(call["cost_usd"] for call in calls), 4),
        "chat": {"requests": len(pings), "ok": sum(ping["status"] == 200 for ping in pings),
                 "p50_s": percentile([ping["seconds"] for ping in pings], 0.50),
                 "max_s": percentile([ping["seconds"] for ping in pings], 1.0)},
        "peak_in_flight": max((value for _, value in series["in_flight"]), default=None),
        "peak_cpu_cores": round(max((value for _, value in series["cpu_cores"]), default=0), 3),
        "peak_memory_mb": round(max((value for _, value in series["memory_bytes"]), default=0) / 1e6, 1),
    }
    results = HERE / "results"
    results.mkdir(exist_ok=True)
    (results / f"batch_run_{stamp}.json").write_text(json.dumps(
        {"summary": summary, "chat_pings": pings, "series": series, "calls": calls}, indent=1) + "\n")
    with open(results / f"batch_answers_{stamp}.jsonl", "w") as answers:
        for row in batch["results"]:
            answers.write(json.dumps(row) + "\n")
    print(json.dumps(summary, indent=2))
    print(f"saved: loadtest/results/batch_run_{stamp}.json")


if __name__ == "__main__":
    asyncio.run(main())

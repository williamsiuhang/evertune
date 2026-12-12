# Claude Haiku 4.5 through OpenRouter: the integration and how it behaves under load

| | |
| --- | --- |
| **Built** | An `LLM` provider for `anthropic/claude-haiku-4.5`, and a small service around it: chat, batch (prompts × samples), retries, usage records and a dashboard, all in `docker compose` |
| **Under load** | 5,000 real requests through the service: **0 failures, p99 4.62 s**, 15 answers/s at 56 in flight. A bare client ran clean up to 128 in flight (34.6 answers/s) |
| **Failures** | The real provider never returned an error in about 14,000 requests, so error handling was tested against a fake provider: failed requests fell from **20.6% to 0.9%** with retries |
| **Limits of this** | Every result is a floor measured on one day, on one take-home key. No ceiling was found |
| **Spend** | $21.21 of the $50 allowance |

Detail and evidence for every number: [`docs/findings.md`](docs/findings.md). Setup and commands: [`CONTRIBUTING.md`](CONTRIBUTING.md).

## What was built

![System design](docs/design/system-design.png)

| Part | What it does | Where |
| --- | --- | --- |
| Provider | Implements the `LLM` interface with one HTTP call per question, sized like `together.py` | [`llm/openrouter.py`](llm/openrouter.py) |
| LLM service | OpenAI-compatible chat and a batch route; one concurrency limit of `parallelism()` with 8 slots kept for chat; retries; one usage record per provider call | [`service/app.py`](service/app.py) |
| Usage storage | Postgres table `usage_records`: project, client, tokens, cost, latency, result | [`service/usage.py`](service/usage.py) |
| Observability | Prometheus metrics and a Grafana dashboard: provider health, concurrency against the limit, CPU and memory | [`service/metrics.py`](service/metrics.py), [`observability/`](observability/) |
| Clients | Open WebUI for chat; a batch load test; a Postman collection | [`docker-compose.yml`](docker-compose.yml), [`loadtest/`](loadtest/), [`docs/`](docs/) |
| Fake provider | Answers in OpenRouter's format and injects 429s, 500s and hangs, for free | [`loadtest/fake_provider.py`](loadtest/fake_provider.py) |

Simpler than the diagram in two places: the gateway, LLM service and usage service are one FastAPI process, and batch work waits in memory on a semaphore instead of in a queue with workers.

## Behavior under load

| | Bare HTTP client (sweep) | Through the service (batch) |
| --- | --- | --- |
| Workload | 16, 32, 64, 128 in flight, 2 minutes each | 50 prompts × 100 samples, 56 in flight, 5.6 minutes |
| Requests | 8,032 | 5,000, plus 11 chat requests |
| Failures | 0 | 0 (no retries needed) |
| Latency p50 / p95 / p99 (at 128 in flight for the sweep) | 3.67 s / 4.25 s / 4.54 s | 3.63 s / 4.25 s / 4.62 s |
| Answers per second | 4.3 → 34.6 | 15 to 16 |
| Cost | $12.60 | $7.77 computed, $7.77 billed |

![Concurrency sweep](docs/writeup/sweep.png)

![Load run through the service](docs/writeup/load_run.png)

- **Throughput is in-flight requests divided by latency.** Latency did not move with load, so 56 ÷ 3.63 s gives the 15 answers per second measured.
- **The service adds no measurable overhead.** Same latency as the bare client, a fifth of one CPU core, 134 MB of memory at the end of the run.
- **Chat stays fast during a full batch.** With 8 slots reserved, chat answered in 0.74 s (median) while 5,000 batch requests queued.
- **The design target of 30 answers per second needs about 110 in flight.** 128 ran clean with the bare client; it has not been run through the service.

The dashboard during the run:

![Grafana dashboard during the load run](docs/writeup/dashboard.png)

## Model quirks and failure modes

| Quirk | Evidence | Consequence |
| --- | --- | --- |
| Answers differ on every run | At temperature 0.7 and 1.0, two runs of one prompt share about half their brands (120 requests) | One answer is a poor sample; the batch route takes `samples` |
| Temperature 0 repeats one answer exactly, and it is not the typical one | 8 of 8 runs identical; a brand can be in every run at 0 and rare at 0.7 | Do not use 0 to measure how often a brand appears |
| Doubtful brands repeat confidently | "Roka" is in 67 of 100 espresso answers; not checked against a catalog | A risk for whatever consumes the answers; invisible to the provider |
| Reasoning costs more for nothing visible | 53 to 78% more money, 1.6 to 2.3 s slower, same length and brands (80 requests) | Left off |
| A default answer is about 300 tokens of Markdown | 3.6 s, $0.0016; none of 5,000 reached the 1,024-token limit | Predictable cost: about $1.55 per 1,000 answers |
| No rate-limit signal | No rate-limit or `Retry-After` header on any response we received; the limit is a pool shared with other customers (docs) | Cannot slow down in advance; can only react to a 429 |
| Bad input fails fast and free; some is changed silently | 400s in under 0.4 s; `temperature` up to 2 is accepted with no word on what was sent upstream | Validate parameters before sending |
| A refusal looks like a normal answer | HTTP 200, `finish_reason: "stop"` | Left to the caller |
| An error can arrive inside an HTTP 200 | Documented by OpenRouter; could not trigger it | **Not handled yet** |
| Only Haiku is reachable with this key | Gemini 3.8 Flash and GPT-5.4 Mini return 404: blocked by workspace guardrails | No model comparison was possible |

![Brand mention rates from 100 samples](docs/writeup/mentions.png)

## Failure handling

![Retries against a fake provider](docs/writeup/retries.png)

| Failure | What the service does |
| --- | --- |
| 429, 5xx, timeout, dropped connection | Tries again, up to 2 more times; waits about 1 s then 2 s, or as long as `Retry-After` says |
| 400, 401, 402, 403, 404 | Fails at once: a retry cannot fix these |
| Every attempt failed | Chat returns HTTP 502 with the cause; a batch marks that one request failed and carries on |
| Truncated answer; error inside an HTTP 200 | **Not handled:** the first is returned as a success, the second is not retried |

The fault rates are invented and independent per call. A real outage fails many calls in a row, which three quick attempts would not ride out.

## Decisions and tradeoffs

| Decision | Why | What it costs |
| --- | --- | --- |
| Naive provider; retries live in the service | Any provider gets them, and the provider stays the size of `together.py` | The provider used on its own has no retries |
| One process for gateway, service and usage | Simple to run and to explain | Cannot scale out: each copy would have its own limit |
| A semaphore and in-memory batches, no queue | The simplest throttle that works | A restart loses queued work and unread answers |
| 8 of 64 slots reserved for chat | Chat never waits behind a batch | Batch gets 56; the 8 is a guess, not measured demand |
| `parallelism()` of 64 | Half of the 128 that ran clean | 15 answers/s, half the design target |
| A slot is held while waiting to retry | A provider that pushes back gets fewer calls | Failing calls lower throughput |
| Cost computed from token prices | Matched the bill to the cent on 5,000 requests | A price table to keep current |
| Postgres for usage records | Exact billing rows, easy to query | About a billion rows a year at 30 answers/s; needs partitions or a columnar store |
| No streaming, chat memory or auth | Out of scope | The bearer token is only a project name |

## What the experiments do and don't establish

| Established | Not established |
| --- | --- |
| No errors and flat latency from 16 to 128 in flight (bare client) and at 56 in flight through the service | **Any ceiling.** Nothing was reached, so every figure is a floor |
| Throughput scales with in-flight requests; the service is not the bottleneck | Sustained load: the longest run was 5.6 minutes |
| Chat priority holds during a full batch | Other days and peak hours: everything ran within two days, and both load runs on one Saturday |
| Retries work against injected, independent faults | Real provider failures: none occurred, and real outages are not independent |
| Computed cost equals billed cost | Evertune's production path: another key, possibly another upstream provider |
| Temperature 0 is deterministic; above 0, about 100 samples give ±10 points | Answer quality, and anything about Gemini or GPT |
| | 128 in flight through the service; truncation and errors inside a 200 |

## Next steps for production

1. **Provider hardening:** fail on a truncated answer and on an error inside a 200; fail at start-up without a key.
2. **Durable batches:** a queue with workers, batches and answers stored, and one limit shared across processes.
3. **Find the ceiling:** run 128 and above through the service for hours on a weekday; alert on 429 rate, p99 and queue wait.
4. **Outages:** a circuit breaker and a fallback provider or model, since retries only cover brief failures.
5. **Tenancy:** real auth, per-tenant limits, and separate OpenRouter keys for chat and batch with spend caps.
6. **Evals:** a fixed prompt set × samples through the batch route, scored, to catch model changes.

## Run it

```bash
docker compose up -d --build                                   # chat UI :3000, API :8000, Grafana :3001
.venv/bin/python -m pytest                                      # 38 offline tests
.venv/bin/python loadtest/batch_run.py --samples 100           # prints the size and cost; add --confirm to run
.venv/bin/python docs/writeup/make_charts.py                   # redraws the charts above
```

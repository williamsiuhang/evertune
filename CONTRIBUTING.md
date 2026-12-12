# Getting started

How to run what was built for this exercise: an OpenRouter provider for Claude Haiku 4.5 and a small LLM service around it. The exercise itself is in [README.md](README.md).

> [!IMPORTANT]
> The results are in **[WRITEUP.md](WRITEUP.md)**: how the integration behaves under load, the model's quirks, the decisions made and what is left to do. Read it alongside this page.

## 1. Start the stack

Everything runs in Docker. You need Docker and the OpenRouter key.

```bash
cp .env.example .env         # then paste the key after OPENROUTER_API_KEY=
```

```bash
docker compose up -d --build
```

| What | Where | Notes |
| --- | --- | --- |
| Chat UI (Open WebUI) | http://localhost:3000 | Plain chat, no sign-in. Every message is one paid request |
| LLM service | http://localhost:8000 | API docs at `/docs`, metrics at `/metrics` |
| Grafana | http://localhost:3001 | Dashboard "LLM service", no sign-in |
| Prometheus | http://localhost:9090 | Scrapes the service every 5 s |
| Fake provider | http://localhost:8001 | Stands in for OpenRouter and fails on purpose; settings at `/faults` |
| Postgres | `localhost:5433` | Database, user and password are all `llm`; table `usage_records` |

```bash
docker compose down          # add -v to also delete the stored chats and usage records
```

`.env` is gitignored; never commit it.

## 2. Try the API with Postman

Import [`docs/llm-service.postman_collection.json`](docs/llm-service.postman_collection.json) into Postman and run the requests top to bottom. Every request checks its own response, and "Create batch" saves the batch ID for "Get batch".

| Folder | Requests | Cost |
| --- | --- | --- |
| Chat | List models, a chat completion, a bad request (400) | A fraction of a cent |
| Batch | Create a batch, poll it, a bad request (400), an unknown batch (404) | A fraction of a cent |
| Usage and metrics | Usage and cost for the project, Prometheus metrics | Free |
| Fake provider (fault injection) | Show, set and reset the injected faults | Free |

The collection's variables are `baseUrl` (`http://localhost:8000`), `fakeUrl` (`http://localhost:8001`) and `project` (`postman-demo`), which is sent as the bearer token and names the project in the usage records.

The same batch flow with `curl`:

```bash
curl -s localhost:8000/v1/batches -H 'Authorization: Bearer acme' -H 'Content-Type: application/json' \
  -d '{"prompts": ["What is the best CRM for a small team?"], "samples": 3}'   # returns {"id": ...}
curl -s localhost:8000/v1/batches/<id>
curl -s localhost:8000/v1/projects/acme/usage
```

## 3. Read the write-up

[WRITEUP.md](WRITEUP.md) is the other half of this submission. It is short, and mostly tables and charts:

| Section | What it answers |
| --- | --- |
| What was built | The design diagram, and which file holds each part |
| Behavior under load | 5,000 real requests through this stack: failures, latency, throughput, cost |
| Model quirks and failure modes | What Claude Haiku 4.5 and OpenRouter do that a caller must know |
| Failure handling | Retries, measured against the fake provider |
| Decisions and tradeoffs | What was chosen, why, and what it costs |
| What the experiments do and don't establish | The limits of the evidence |
| Next steps for production | What to build next |

The evidence behind each number is in [`docs/findings.md`](docs/findings.md).

## Reference

### Routes

| Route | What it does |
| --- | --- |
| `GET /v1/models`, `POST /v1/chat/completions` | Chat. Sends the system message and the last user message; no streaming or memory |
| `POST /v1/batches`, `GET /v1/batches/{id}` | Asks each prompt `samples` times; returns at once, then poll. Kept in memory only |
| `GET /v1/projects/{id}/usage` | Requests, tokens and computed cost for one project |
| `GET /metrics` | Prometheus metrics |

Chat and batch share the provider's concurrency limit (`OPENROUTER_PARALLELISM`, 64). Batch may hold all but `CHAT_RESERVED` (8) of those slots, so by default batch gets 56 and 8 are always free for chat. The project is whatever bearer token the caller sends (`default` if none); real auth is out of scope.

**Errors.** A provider call that fails with a 429, a 5xx, a timeout or a dropped connection is tried again up to `MAX_RETRIES` times, waiting about 1 s and then 2 s, or as long as a 429's `Retry-After` says. Errors a retry cannot fix (400, 401, 402, 403, 404) fail at once. When every attempt fails, chat returns HTTP 502 and a batch marks that one request as failed. Each attempt is one usage record.

### Configuration

All settings are environment variables in `.env`. Only the key is required.

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | none (required) | The key Evertune supplied |
| `OPENROUTER_MODEL` | `anthropic/claude-haiku-4.5` | OpenRouter model ID |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | API root |
| `OPENROUTER_PARALLELISM` | `64` | Provider: most requests in flight at once, returned by `parallelism()`. Tested clean up to 128 |
| `CHAT_RESERVED` | `8` | Service: provider slots kept free for chat; batch may use the rest |
| `MAX_PENDING` | `10000` | Service: unfinished batch requests allowed before new batches get HTTP 429 |
| `MAX_RETRIES` | `2` | Service: extra attempts after a provider call fails with a 429, a 5xx or a timeout |
| `RETRY_BACKOFF_S` | `1` | Service: seconds before the first retry; each further wait doubles |

`DATABASE_URL` is set in `docker-compose.yml`, because it points at the Postgres container.

### Where the code is

| Part | File |
| --- | --- |
| Provider: the `LLM` interface, one HTTP call per question, like the Together provider | [`llm/openrouter.py`](llm/openrouter.py) |
| Service: routes, concurrency limit, retries | [`service/app.py`](service/app.py) |
| Usage records and cost | [`service/usage.py`](service/usage.py) |
| Metrics, Prometheus and Grafana setup | [`service/metrics.py`](service/metrics.py), [`observability/`](observability/) |
| Fake provider and load test | [`loadtest/`](loadtest/) |

### Testing against the fake provider

`loadtest/fake_provider.py` answers in OpenRouter's format and fails a chosen share of requests. It is free, so it is how the service's error handling is tested.

```bash
# point the service at the fake provider (the model name makes its cost $0 in the usage records)
OPENROUTER_BASE_URL=http://fake-provider:8001/v1 OPENROUTER_MODEL=fake/model docker compose up -d llm-service

# fail 15% of requests with a 429 and 5% with a 500; answers take 0.5 s
curl -s -X PUT localhost:8001/faults -H 'Content-Type: application/json' -d '{"rate_429": 0.15, "rate_500": 0.05, "latency_s": 0.5}'
curl -s localhost:8001/faults       # the settings, and a count of what was served
curl -s -X DELETE localhost:8001/faults

# back to OpenRouter
docker compose up -d llm-service
```

Settings: `rate_429`, `rate_500`, `rate_hang` (no reply, so the 30 s timeout fires), `latency_s`, `retry_after_s`, `hang_s`.

## Tests, load test and experiments

These run on your machine, outside Docker, and need a Python environment. The stack above does not.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

**Tests.** The offline suite uses no network and costs nothing.

```bash
.venv/bin/python -m pytest
```

```bash
set -a; source .env; set +a; .venv/bin/python -m pytest -m live tests/live   # one real request, about $0.002
```

**Load test.** `loadtest/batch_run.py` sends one Evertune-shaped batch (the prompts in `loadtest/prompts.json`, each asked `--samples` times) through the batch route, with a chat request every 30 s alongside. It needs the stack running, and writes latency, tokens, cost, in-flight, CPU and memory to `loadtest/results/`. Point the service at the fake provider first to try it for free.

```bash
.venv/bin/python loadtest/batch_run.py --samples 100            # prints the size and cost, sends nothing
```

```bash
.venv/bin/python loadtest/batch_run.py --samples 100 --confirm  # 5,000 real requests, about $8
```

**Charts.** Redraws the write-up's charts from the saved results. It needs Google Chrome.

```bash
.venv/bin/python docs/writeup/make_charts.py
```

**Discovery experiments.** The scripts in `loadtest/discovery/` measured the model before the service existed; their results are in `docs/findings.md`. To check the key and the model's price with two free requests:

```bash
.venv/bin/python loadtest/discovery/a_smoke.py --info-only
```

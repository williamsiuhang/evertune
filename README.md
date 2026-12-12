# Evertune Take-home Exercise: Adding an LLM Provider

> **Submission write-up: [WRITEUP.md](WRITEUP.md).** Setup and commands for what was built are under [Local setup](#local-setup) below.

This repo contains a small sample of our LLM vendor integration. We'd like you to add support for a model accessed through [OpenRouter](https://openrouter.ai/docs/quickstart) and report back on your findings.

# Setup

Develop and run the exercise locally. We will provide your individual OpenRouter API key; no GCP account, cloud deployment, or personal payment method is required.

- API base URL: `https://openrouter.ai/api/v1`
- Authentication: your supplied key as a Bearer token. Keep it in an environment variable such as `OPENROUTER_API_KEY`, not in source control, logs, or your submission.
- Inference allowance: **$50 total across all available models**, with no automatic reset. Contact us if access fails or you need more allowance; don't spend your own money.

Available models:

| Model | OpenRouter model ID |
| --- | --- |
| Google Gemini 3.8 Flash | `google/gemini-3.8-flash` |
| OpenAI GPT-5.4 Mini | `openai/gpt-5.4-mini` |
| Anthropic Claude Haiku 4.5 | `anthropic/claude-haiku-4.5` |

The key is restricted to these models and approved providers. The existing Together provider is a reference; no Together key is needed. Use synthetic or public inputs, not confidential or customer data.

# What to build

Implement a model from the list above as a provider in this system, and investigate how the integration behaves under realistic load. We care about both halves of that sentence: a working integration *and* the evidence you'd want before pointing real traffic at it.

How you structure the code is up to you — the existing providers are a reference, not a template. If something about your chosen model or API doesn't fit those patterns, deviate and tell us why.

For the scale half: design and run whatever load tests, harnesses, or experiments you'd want to see before signing off on this for production, within the supplied allowance. Show us the numbers, the failure modes you uncovered, and the headroom (or lack thereof) you found. Be clear about what your experiments do and don't establish.

# Deliverables

We're less interested in a "completed checklist" and more interested in what you learned. In your write-up, we'd like to see:

- How the integration behaves under realistic load. Pick a workload, run it, and tell us what you observed.
- Anything you discovered about this model — quirks, failure modes, parameters that mattered, things that surprised you compared to other LLMs you've used.
- Decisions you made and the tradeoffs behind them. If you tried something that didn't work, that's worth including too.
- What you'd want to do next if this were going to production, and what you'd want to know before getting there.

# Local setup

1. Create a virtual environment and install the pinned dependencies:

   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env` and paste the supplied key after `OPENROUTER_API_KEY=`. `.env` is gitignored; never commit it.

   | Variable | Required | Default | Meaning |
   | --- | --- | --- | --- |
   | `OPENROUTER_API_KEY` | yes | none | The key Evertune supplied |
   | `OPENROUTER_MODEL` | no | `anthropic/claude-haiku-4.5` | OpenRouter model ID |
   | `OPENROUTER_BASE_URL` | no | `https://openrouter.ai/api/v1` | API root |
   | `OPENROUTER_PARALLELISM` | no | `64` | Provider: most requests in flight at once, returned by `parallelism()`. Tested clean up to 128 |
   | `CHAT_RESERVED` | no | `8` | Service: provider slots kept free for chat; batch may use the rest |
   | `MAX_PENDING` | no | `10000` | Service: unfinished batch requests allowed before new batches get HTTP 429 |
   | `MAX_RETRIES` | no | `2` | Service: extra attempts after a provider call fails with a 429, a 5xx or a timeout |
   | `RETRY_BACKOFF_S` | no | `1` | Service: seconds before the first retry; each further wait doubles |

   `DATABASE_URL` is set in `docker-compose.yml`, because it points at the Postgres container.
3. Check the setup without sending any requests:

   ```bash
   .venv/bin/python experiments/a_smoke.py --dry-run
   ```

4. Check the key and the model's price. This sends two requests that cost nothing:

   ```bash
   .venv/bin/python experiments/a_smoke.py --info-only
   ```

Discovery experiments live in `experiments/`; see issue #2 and `AGENTS.md`.

# The OpenRouter provider

`llm/openrouter.py` implements the `LLM` interface with one HTTP call per question, like the Together provider. It reads `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` and `OPENROUTER_BASE_URL` from the environment (not from `.env`).

# The LLM service and demo stack

`service/app.py` is a small API in front of the provider: OpenAI-compatible chat, batches, usage and metrics. `docker compose` runs it with everything around it. It needs Docker and a filled-in `.env`.

```bash
docker compose up -d --build
docker compose down          # add -v to also delete the stored chats and usage records
```

| What | Where | Notes |
| --- | --- | --- |
| Chat UI (Open WebUI) | http://localhost:3000 | Plain chat, no sign-in. Every message is one paid request |
| LLM service | http://localhost:8000 | API docs at `/docs`, metrics at `/metrics` |
| Grafana | http://localhost:3001 | Dashboard "LLM service", no sign-in |
| Prometheus | http://localhost:9090 | Scrapes the service every 5 s |
| Fake provider | http://localhost:8001 | Stands in for OpenRouter and fails on purpose; settings at `/faults` |
| Postgres | `localhost:5433` | Database, user and password are all `llm`; table `usage_records` |

Routes:

| Route | What it does |
| --- | --- |
| `GET /v1/models`, `POST /v1/chat/completions` | Chat. Sends the system message and the last user message; no streaming or memory |
| `POST /v1/batches`, `GET /v1/batches/{id}` | Asks each prompt `samples` times; returns at once, then poll. Kept in memory only |
| `GET /v1/projects/{id}/usage` | Requests, tokens and computed cost for one project |
| `GET /metrics` | Prometheus metrics |

Chat and batch share the provider's concurrency limit (`OPENROUTER_PARALLELISM`, 64). Batch may hold all but `CHAT_RESERVED` (8) of those slots, so by default batch gets 56 and 8 are always free for chat. The project is whatever bearer token the caller sends (`default` if none); real auth is out of scope.

**Errors.** A provider call that fails with a 429, a 5xx, a timeout or a dropped connection is tried again up to `MAX_RETRIES` times, waiting about 1 s and then 2 s, or as long as a 429's `Retry-After` says. Errors a retry cannot fix (400, 401, 402, 403, 404) fail at once. When every attempt fails, chat returns HTTP 502 and a batch marks that one request as failed. Each attempt is one usage record.

A Postman collection with every route is in [`docs/llm-service.postman_collection.json`](docs/llm-service.postman_collection.json): import it and run the requests top to bottom. The chat and batch requests spend a fraction of a cent each.

```bash
curl -s localhost:8000/v1/batches -H 'Authorization: Bearer acme' -H 'Content-Type: application/json' \
  -d '{"prompts": ["What is the best CRM for a small team?"], "samples": 3}'   # returns {"id": ...}
curl -s localhost:8000/v1/batches/<id>
curl -s localhost:8000/v1/projects/acme/usage
```

## Testing against the fake provider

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

## Load test

`loadtest/batch_run.py` sends one Evertune-shaped batch (the prompts in `loadtest/prompts.json`, each asked `--samples` times) through the batch route, with a chat request every 30 s alongside. It reads per-call latency, tokens and cost from the usage records and in-flight, CPU and memory from Prometheus, and writes them to `loadtest/results/`. It needs the stack running.

```bash
.venv/bin/python loadtest/batch_run.py --samples 100            # prints the size and cost, sends nothing
.venv/bin/python loadtest/batch_run.py --samples 100 --confirm  # 5,000 real requests, about $8
```

Point the service at the fake provider first to try it for free. Results so far are in `docs/findings.md`.

# Tests

```bash
.venv/bin/python -m pytest                      # offline suite: no network, no cost
set -a; source .env; set +a; .venv/bin/python -m pytest -m live tests/live   # one real request, about $0.002
```


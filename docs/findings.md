# Findings log

What we learned about Claude Haiku 4.5 accessed through OpenRouter, collected as we go. This is the raw material for the final write-up (see `AGENTS.md`, section 5).

Entry format: date, a short title, what happened, the evidence (numbers, logs, a test), and the related issue.

## Phase 0 summary and inputs to the design

Written 2026-12-12, after experiments A to E (issue #2, section F). This section is the entry point; the dated entries below it hold the tables and evidence. Everything here describes **Claude Haiku 4.5 through OpenRouter, served by Google Vertex, on one take-home key**, in sessions on 2026-12-12. About 1,100 requests were sent for $0.68.

### What we learned, in one table

| | Question | Answer | How sure |
| --- | --- | --- | --- |
| A | What does a response contain? | About 325 tokens of Markdown in 3.8 s for $0.0017. Tokens and cost add up exactly. | Measured, 140 requests |
| B | What does reasoning cost? | 53 to 78% more money and 1.6 to 2.3 s more time, with no change in answer length or brands. | Measured, 80 requests, one run per prompt |
| C | How repeatable are answers? | Temperature 0 repeats one answer exactly. Above 0 every answer differs and two runs share about half their brands. | Measured, 120 requests, 5 prompts |
| D | How can a request go wrong? | Bad input fails fast and free. Several parameters are changed or ignored silently. A refusal looks like a normal answer. | Measured, one request per case |
| E | Where is the rate limit? | Not found. 32 requests per second for 20 seconds with short answers: no errors, flat latency. | Measured floor only |
| H | How many requests can be in flight with default-length answers? | 128, at least. 8,032 requests at 16 to 128 in flight for two minutes each: no errors, same latency at every level. | Measured floor only |
| | Is there a limit to find? | No per-key limit. The ceiling is a provider pool shared with other OpenRouter customers. | Docs only |
| G | How does Haiku compare with the other two models? | Not run: the key cannot reach them. | Published facts only |

### Candidate non-functional requirements

Each row is a starting point for the owner to accept, change or drop in the design.

| Requirement | Candidate value | Measured basis |
| --- | --- | --- |
| Latency, default-length answer | p50 under 4 s, p99 under 5 s | 140 sequential requests: p50 3.82 s, p95 4.44 s, p99 4.62 s, max 4.64 s |
| Latency, short answer (30-word system prompt, `max_tokens` 60) | p50 under 1 s, p99 under 1.5 s | 846 requests at up to 32/s: p50 0.95 s, p99 1.26 s, max 1.92 s |
| Throughput | At least 30 default-length answers per second | H: 34.6 answers per second for two minutes at 128 in flight (636,000 output tokens per minute), no errors |
| Error rate with valid input | Under 1% | 0 failures in about 9,100 valid requests. With zero failures seen, the true rate is below about 0.04% with 95% confidence, for these conditions only |
| Cost | $1.70 per 1,000 default answers; $0.28 per 1,000 short answers | Mean cost per request, exact to the token |
| Correctness of accounting | Reported tokens and cost match the bill | `cost` = input × $1/M + output × $5/M on every response checked |

Latency is set by output length: about 87 output tokens per second (slowest request 71). Input length barely matters: 18,000 input tokens took 4.2 s.

### Recommended defaults

| Setting | Recommendation | Why |
| --- | --- | --- |
| Reasoning | Off (the model's default) | B: cost and latency up, nothing gained |
| `temperature` | Pass the caller's value through; no provider default | C: 0 gives a repeatable but unrepresentative answer; above 0 needs repeated sampling. The interface already takes it per call |
| `max_tokens` | Set one explicitly; 1,024 as a starting value | The longest default answer was 403 tokens, so 1,024 never truncated in our data and bounds cost and time. Without it the cap is the model's 64,000 |
| Client timeout | 30 s | 1,024 tokens at the slowest observed speed (71 tokens/s) is about 15 s; 30 s is twice that. An abandoned request costs only its input plus what was generated (D) |
| System prompt | The caller's; note that it controls length | D: "plain text, at most 50 words" cut tokens, time and cost by about four times and removed Markdown |
| Parameters | Send only ones the model supports; consider `provider.require_parameters: true` | D: `seed` and `logprobs` are ignored silently otherwise |
| Message order | System message first | The Together provider sends it second. Haiku tolerated that, but it is not something to rely on |

### Failure modes the design must handle

| What happens | How to recognize it | Retry? | Suggested handling |
| --- | --- | --- | --- |
| Provider out of capacity | 429, `error.metadata.limit_source: "upstream_provider_shared_pool"` (docs; not seen) | Yes, with backoff | Bounded retries; honor `Retry-After` if present, though none is promised |
| Too much spend in flight for the key | 402, `limit_source: "openrouter_in_flight_budget"` (docs; not seen) | Yes, after `Retry-After` | Lower concurrency |
| Out of credit or key limit reached | 402, `limit_source: "openrouter_credits"` or `"openrouter_key_limit"` (seen once; it cleared in minutes) | Not automatically | Surface it; do not loop |
| Provider error or overload | 502, 503, 529 (docs; not seen) | Yes, with backoff | Bounded retries |
| Error after generation started | 200 with an `error` object at the top level or on the choice, `finish_reason: "error"` (docs; could not trigger) | Yes | Check the body on every 200 |
| Timeout or connection failure | No HTTP response (seen with a 1 s client timeout) | Yes | Retry; the abandoned request costs little |
| Truncated answer | 200, `finish_reason: "length"` | No | Return it marked as truncated, or raise; never as a plain success |
| Empty answer | 200, empty `content` (docs: happens when reasoning uses all of `max_tokens`; not seen with reasoning off) | No | Treat as a failure |
| Refusal or non-answer | 200, `finish_reason: "stop"`, text declines or asks what you want (seen: tobacco, blank question) | No | Invisible to the provider; reject blank questions before sending, and leave refusal detection to the caller |
| Bad request | 400: bad parameter, unknown model, oversized prompt, empty user message | No | Surface the message and `error.metadata.raw` |
| Bad or missing key | 401 | No | Fail at start-up, before any request |
| Model or provider not allowed | 404 with `failed_routing_step` in the metadata (seen for Gemini and GPT) | No | Surface as a configuration error |
| Silent parameter changes | No signal: `max_tokens` raised when a reasoning budget is set; reasoning dropped when `max_tokens` is small; unsupported parameters ignored | n/a | Avoid the combinations; validate parameters |
| Invented or misplaced brands | No signal: "Roka Yokan", "Guidepoint", "Stripe Payroll" (C) | n/a | Out of the provider's scope; a risk for whatever consumes the answers |

### Concurrency and retries: a starting point

- **`parallelism()`**: no measured ceiling exists, but H held 128 requests in flight for two minutes with no errors and unchanged latency, so the Together value of 100 is inside what was tested. A defensible choice is a configurable value defaulting to 64: half the highest level shown clean, because the pool is shared and the test was one evening. The value is per process; total load is workers × parallelism, which is a question for Evertune.
- **Think in output tokens per minute, not only requests.** Google's default quota for Haiku 4.5 is 250,000 output tokens per minute per project, which is 13 default-length answers per second. OpenRouter's pool is larger and shared, but the same quantity is what runs out.
- **Retries**: bounded (for example 3 attempts) with exponential backoff and jitter, only for the rows marked "Yes" above. Nothing warns of a limit in advance; successful responses carry no rate-limit headers.
- **Spend tracking**: add up `usage.cost` from responses. `GET /key` lags by 30 to 45 seconds and reported $50 remaining while requests were failing.

### How Haiku compares with the other two models (published facts only)

Experiment G could not run. From OpenRouter's model list on 2026-12-12:

| | Claude Haiku 4.5 | Gemini 3.8 Flash | GPT-5.4 Mini |
| --- | --- | --- | --- |
| Price per million tokens (in / out) | $1.00 / $5.00 | $0.75 / $3.75 | $0.75 / $4.50 |
| Reasoning | Optional, off by default | Mandatory | Optional, off by default |
| `temperature` | Yes | Yes | No |
| `seed` | No | Yes | Yes |
| Context length | 200,000 | 1,048,576 | 400,000 |
| Reachable with our key | Yes, via Google Vertex only | No (guardrails) | No (guardrails) |

Haiku is the most expensive of the three per token, and the only one where a request can run with no reasoning cost and a caller-set temperature. Nothing here says which gives better answers.

### The existing code, in the light of these findings

`llm/together.py` is the reference provider. Four things in it would be wrong or invisible on this path:

- It sends the system message after the user message.
- It sends `logprobs=1`, which Haiku ignores, and discards the result anyway.
- It returns `message.content` without looking at `finish_reason`, so a truncated, empty or errored answer is returned as a success.
- It has no timeout, no retry and no check that its model setting is present.

The interface itself (`LLM.SimpleResponse`: `answer`, `input_tokens`, `output_tokens`) has no place for a finish reason, cost, reasoning tokens or the upstream provider.

### Proposed split of the remaining allowance

$49.32 was left when this was written. Experiment H then spent $12.62 of the load-test line, leaving about $36.70.

| Use | Budget | What it buys |
| --- | --- | --- |
| Phase 2: live checks while building | $2 | About 1,000 default-length requests |
| Phase 3: load tests | $20 | About 12,000 default-length requests, or 70,000 short ones |
| Reserve | $27 | Reruns, a second time of day, and G if Evertune fixes the guardrails |

### What phase 0 did not establish

- **Any ceiling.** No rate limit, error or slowdown was reached, including at 128 in flight (H).
- **Sustained load.** The longest window was two minutes (H).
- **Other times of day, other days, model updates.** Everything ran in about 45 minutes on one evening.
- **Evertune's production path.** One take-home key, one upstream provider, no fallback, OpenRouter's shared capacity.
- **Answer quality.** Only length, format and brand lists were examined, and brands by a hand-built list.
- **Other models.** Gemini 3.8 Flash and GPT-5.4 Mini were unreachable.

### Open questions for the owner's design

1. **What workload is "realistic"?** Requests per second, how many repeats per prompt (C says one answer is a poor sample), and default-length or short answers. This sets the phase 3 target and the meaning of headroom.
2. **Should `SimpleResponse` grow?** A truncated or refused answer cannot be reported through the current fields. Options: extend the dataclass (finish reason, cost, reasoning tokens), raise exceptions for non-answers, or keep the interface and log the rest through observability.
3. **What should `output_tokens` mean?** Proposal from B: the billed figure (`completion_tokens`, which includes reasoning). With reasoning off the question does not arise.
4. **Who owns `max_tokens`, timeout and reasoning?** The interface passes only `temperature`. They can be provider configuration (environment variables) or stay fixed.
5. **Plain `httpx` or the `openai` SDK?** Experiments used `httpx` to see raw responses. The SDK brings retries and types but hides OpenRouter-only fields such as `provider` and `cost`.
6. **Is refusal or invented-brand detection in scope?** The provider cannot see either from response fields.

## Phase 0 log (#2)

### 2026-12-11: The exercise moved from Vertex to OpenRouter

**What happened.** Evertune changed the take-home (upstream commit `77f2fb4`). It now asks for one of three models through OpenRouter, with a supplied key and a $50 allowance. The owner first chose `google/gemini-3.8-flash`, then switched to `anthropic/claude-haiku-4.5` on 2026-12-12 because the key cannot reach Gemini (see below). The earlier Vertex attempts are kept at the end of this file because two of their lessons still apply: models get retired, and setup errors need their details read.

**What this changes for the write-up.** Every number we measure describes this key on OpenRouter's shared capacity. It says nothing certain about Evertune's production account or about direct access to Google. Each result should state this limit.

### 2026-12-11: (From the docs, not yet measured) what to expect from OpenRouter

Read from OpenRouter's API docs on 2026-12-11. Nothing here has been confirmed by a request yet; experiment A and D check each point.

| Claim in the docs | Why it matters | Checked in |
| --- | --- | --- |
| Paid models have "no platform-level request cap". Only free models have a fixed requests-per-minute limit. | There is no published number to aim the rate-limit probe at. Limits, if any, come from the upstream provider or from the key's spending limit. | A, E |
| A failure after generation starts comes back as **HTTP 200** with an `error` object, either at the top level or on the choice with `finish_reason: "error"`. | Checking the status code is not enough. The provider must inspect the body. | D |
| If reasoning uses the whole `max_tokens`, the response is HTTP 200 with `finish_reason: "length"` and empty content. | An empty answer is a normal outcome that needs handling, and it is still billed. | D |
| For Gemini 3 models, `reasoning.effort` is mapped to Google's thinking level, and Google decides the real number of reasoning tokens. | A token budget for reasoning cannot be set exactly; the sweep in B uses effort levels. | A, B |
| `usage` always includes `cost`, plus reasoning and cached token counts. | Cost per request can be measured directly, without a price table. | A |
| Spending past the key's limit returns 402; some budget blocks return 403. `Retry-After` is sent on 429 and 503. | 402 and 403 are not retryable; 429 and 503 are, and say when. | D, E |

**Evidence.** https://openrouter.ai/docs/api-reference/limits , https://openrouter.ai/docs/api-reference/errors , https://openrouter.ai/docs/use-cases/reasoning-tokens , https://openrouter.ai/docs/use-cases/usage-accounting

### 2026-12-12: Only Claude Haiku 4.5 works with the key; guardrails block Gemini and GPT

**What happened.** Free lookups with the supplied key (no chat request sent yet):

| Model | In `GET /models` with the key | Providers the key may use | Providers without the key |
| --- | --- | --- | --- |
| `google/gemini-3.8-flash` | no | **none** | 6 (AI Studio and Vertex; flex, standard, priority) |
| `openai/gpt-5.4-mini` | no | **none** | 4 (OpenAI flex, standard, fast; Azure) |
| `anthropic/claude-haiku-4.5` | yes | 1: `google-vertex/global` | 4 (Anthropic, Vertex, Bedrock, Azure) |

The README says the key is "restricted to these models and approved providers". The lookups suggest the approved-provider list leaves no provider for two of the three models. **Confirmed by 3 real chat requests** (below).

**The requests.** All 3 smoke requests to `google/gemini-3.8-flash` failed with HTTP 404, in 2.0 s for the first and 0.05 s for the next two:

```
0 endpoints out of 2 requested are available matching your guardrail restrictions and data policy.
ZDR violation (guardrail): 2 endpoints excluded; set by your organization
Provider not allowed by guardrail: 1 endpoint excluded; set by your organization
failed_routing_step: Filter by Guardrails
```

- The cause is on Evertune's side: guardrails on their OpenRouter workspace (`take-home-candidates`). A zero-data-retention (ZDR) rule removes both standard Gemini endpoints, and the allowed-provider list removes one of them as well. We cannot change either.
- The routing funnel in the error shows 7 endpoints, cut to 2 before guardrails because flex and priority tiers need an opt-in, then cut to 0 by the guardrails.
- **For the provider design:** this 404 is a configuration error, not a missing model, and retrying cannot fix it. The body's `metadata.failed_routing_step` and `ineligibility_reasons` say so; the status code alone does not. It is the OpenRouter version of the Vertex lesson at the end of this file.
- Rejected requests cost nothing: the key still shows $0 used after all of them.

**The other two models** (one request each):

| Model | Result | Cause |
| --- | --- | --- |
| `openai/gpt-5.4-mini` | HTTP 404, same guardrail error | Allowed-provider list removes one endpoint, the ZDR rule removes the other |
| `anthropic/claude-haiku-4.5` | **HTTP 402** "Insufficient credits", `limit_source: openrouter_credits`, at 02:28 UTC. **Works from 02:32 UTC onward** | It passes the guardrails. The 402 was temporary: most likely Evertune's OpenRouter account had no credit balance yet and was topped up minutes later |

**Claude Haiku 4.5 works; the other two stay blocked.** Five minutes after the 402, the owner's own request succeeded, and so did five more with `max_tokens` from 100 to 64,000 and with none. The size of the output limit therefore did not cause the 402, which rules out the other explanation (OpenRouter reserving credit for the largest possible answer). We cannot see Evertune's account, so "topped up in between" is an inference.

What this means for the design:
- **A 402 is not always permanent.** It should not be retried in a tight loop, but it should also not be treated as fatal for the whole run: surface it, and let a later attempt succeed.
- **`GET /key` cannot predict success.** It reported $50 remaining while the account behind the key could not pay for one request. The key limit is a cap, not a balance.
- **`GET /key` usage lags.** Right after six successful requests it showed the cost of one ($0.000079). Spend tracking during a load test should add up the `usage.cost` of each response, not poll the key.
- A "Say hi" request cost $0.00008 (9 tokens in, 14 out) and was served by Google Vertex.

**Key limits.** $50 key limit, $0 used, no reset, not free tier. The key sits in a workspace with a separate $300 budget, presumably shared with other candidates; the $50 key limit is the one that applies. The deprecated `rate_limit` field reports `requests: -1`, which fits the docs' "no platform-level request cap".

**Evidence.** Lookups: `loadtest/discovery/results/a_smoke_20261212T022325Z.json` (Gemini), `...022327Z.json` (GPT), `...022329Z.json` (Claude). The 3 failed Gemini requests: `...022541Z.json`. Claude 402: `...022804Z.json`. GPT 404: `...022806Z.json`. Claude working: `a_credit_probe_20261212T023328Z.json`.

### 2026-12-12: What OpenRouter's model list says about the three models

From the public model list, before any chat request.

| | Gemini 3.8 Flash | GPT-5.4 Mini | Claude Haiku 4.5 |
| --- | --- | --- | --- |
| Standard price per million tokens (in / out) | $0.75 / $3.75 | $0.75 / $4.50 | $1.00 / $5.00 |
| Reasoning | **mandatory**, on by default; efforts low, medium (default), high | optional, off by default | optional |
| `temperature` accepted | yes | **no** | yes |
| `seed` accepted | yes | yes | no |
| Context length | 1,048,576 | 400,000 | 200,000 |

What this means:
- **Gemini's reasoning cannot be turned off.** Reasoning tokens are billed at the output price, so every Gemini request pays for some. Experiment B sweeps low, medium and high; there is no "off" setting.
- **GPT-5.4 Mini does not accept `temperature`.** Experiment G cannot hold temperature equal across the three models, and a provider written for one model cannot assume every parameter exists on another.
- Gemini has cheaper "flex" and dearer "priority" endpoints (half and 1.8 times the standard price). Which one a request uses is a cost and latency decision for the design.
- Gemini's entry in the model list shows $0.825 / $4.125, which matches none of its endpoints. The cost reported on real responses is the number to trust.

**Evidence.** The same three result files.

### 2026-12-12: A. What a default Claude Haiku 4.5 response looks like

**What happened.** Three prompts (`rec-01`, `cmp-01`, `fact-03`), one at a time, with no parameters set beyond the model and messages. All three succeeded.

| Prompt | Latency | Tokens in / out | Output tokens per second | Cost |
| --- | --- | --- | --- | --- |
| `rec-01` | 4.05 s | 39 / 359 | 89 | $0.001834 |
| `cmp-01` | 4.02 s | 41 / 318 | 79 | $0.001631 |
| `fact-03` | 3.14 s | 35 / 277 | 88 | $0.001420 |

**Response anatomy.**
- Top level: `id`, `model`, `provider` ("Google", meaning Google Vertex), `choices`, `usage`. `system_fingerprint` and `service_tier` are null.
- The choice has `finish_reason: "stop"` and `native_finish_reason: "end_turn"` (Anthropic's own value). The message has `content`, plus `refusal: null` and `reasoning: null`.
- `usage` has `prompt_tokens`, `completion_tokens`, `total_tokens`, `cost`, and detail objects for cached, reasoning, audio and image tokens, all 0 here.
- Successful responses carry **no rate-limit headers**. The only useful header is `x-generation-id`, which equals the body's `id`.

**The numbers add up.**
- `total_tokens` equals input plus output on every response.
- `cost` equals exactly input × $1/M plus output × $5/M. OpenRouter adds no per-request fee, and `cost_details.upstream_inference_cost` equals `cost`.
- With reasoning off, `reasoning_tokens` is 0, so `output_tokens` has only one possible meaning. The token-accounting decision waits for B, where reasoning is on.

**What this means.**
- **Latency is set by answer length.** About 80 to 90 output tokens per second, so a 300-token answer takes 3 to 4 seconds. A timeout and a `max_tokens` default have to be chosen together.
- **Answers are long and formatted by default:** about 300 tokens of Markdown with headings, bold text and, in one case, a table. The system prompt asked for a concise answer. Anything that extracts brand names has to cope with Markdown, and a typical request costs about $0.0016, so 1,000 requests cost about $1.60.
- A request can fail only in the ways already seen (404 guardrail, 402 credits); no empty or partial answer appeared in this small sample. D looks for those on purpose.

**Evidence.** `loadtest/discovery/results/a_smoke_20261212T023612Z.json`. Issue #2, section A.

### 2026-12-12: B. Reasoning costs 50 to 80% more and adds about 2 seconds, with no visible benefit

**What happened.** 20 prompts × 4 reasoning settings on Claude Haiku 4.5, 80 requests, one at a time, settings interleaved per prompt. No other parameter was set, so every request ran at the default temperature. All 80 succeeded with `finish_reason: "stop"`. Cost: $0.186.

| Setting | p50 latency | p95 latency | Input tokens | Output tokens (of which reasoning) | Answer tokens | Cost per request | vs. off |
| --- | --- | --- | --- | --- | --- | --- | --- |
| off (default) | 3.50 s | 4.22 s | 38 | 305 (0) | 305 | $0.00156 | |
| budget 1,024 | 5.06 s | 6.25 s | 68 | 464 (166) | 299 | $0.00239 | +53% cost, +1.6 s |
| budget 4,096 | 5.40 s | 6.62 s | 68 | 502 (202) | 300 | $0.00258 | +65% cost, +1.9 s |
| effort high | 5.76 s | 7.06 s | 68 | 544 (237) | 307 | $0.00279 | +78% cost, +2.3 s |

Token counts are means over 20 requests. With 20 requests per setting, p95 is the second-slowest request, so treat it as rough.

**What the numbers say.**
- **The budget is a ceiling the model stays far below.** With a 4,096-token budget the most reasoning used was 318 tokens. Quadrupling the budget raised the median from 153 to 214 tokens. These prompts are simple, so the model does not think for long.
- **The answer does not get longer or shorter.** About 300 answer tokens at every setting. Reasoning is pure added cost and time here.
- **Reasoning adds 30 input tokens** to every request (38 to 68), before any reasoning happens.
- **Reasoning is billed as output** at $5 per million tokens, and `cost` still equals input × $1/M + output × $5/M exactly.
- Without reasoning, latency barely varies by prompt category: 3.2 s for brand facts (266 tokens) to 3.8 s for recommendations (318 tokens).

**How reasoning appears in the response.** `message.reasoning` holds the reasoning as plain text, separate from `message.content`. `message.reasoning_details` holds the same text with a `signature` of 1,200 to 2,000 characters. `completion_tokens` includes the reasoning tokens, and `completion_tokens_details.reasoning_tokens` says how many. With reasoning off, `reasoning` is null and `reasoning_details` is absent.

**Token accounting decision (proposed).** `completion_tokens` is what is billed, and it is the only figure that matches cost. Returning answer-only tokens as `output_tokens`, as the name suggests, would understate cost by a third or more with reasoning on. Proposal for the design: `output_tokens` = `completion_tokens` (billed), with reasoning tokens available separately. With reasoning off, the recommended default, the two are equal and the question does not arise.

**Brands: no effect that can be told apart from noise.** Brand lists were compared across settings for the 16 prompts that have a brand list (`loadtest/discovery/brands.json`).

| Pair of settings | Shared brands (Jaccard), 8 recommendation prompts | Same first brand |
| --- | --- | --- |
| off vs. budget 1,024 | 0.50 | 3 of 8 |
| off vs. budget 4,096 | 0.59 | 3 of 8 |
| off vs. effort high | 0.59 | 3 of 8 |
| budget 1,024 vs. budget 4,096 | 0.56 | 4 of 8 |
| budget 1,024 vs. effort high | 0.55 | 5 of 8 |
| budget 4,096 vs. effort high | 0.63 | 5 of 8 |

Two reasoning settings differ from each other about as much as either differs from "off". Every request ran at the default temperature, so the differences are most likely ordinary run-to-run variation, not an effect of reasoning. **This experiment cannot separate the two.** Experiment C measured run-to-run variation directly: at the default temperature, two reasoning-off answers to the same recommendation prompt share 0.52 of their brands on average. The values in this table (0.50 to 0.63) sit at that level, so **reasoning has no brand effect beyond ordinary noise** in this data.

What is already clear: **one answer is a poor sample.** The same question gave a different first-mentioned brand in 5 of 8 recommendation prompts, and only about half the brands were shared between two answers.

**Four things found along the way.**
- **Brands that look invented or misplaced.** One answer recommended a "Roka Yokan" espresso machine as "Best Value", which is not an espresso machine as far as I know. Two separate answers listed "Guidepoint" as a payroll provider; Guidepoint is an expert-network company, and the model may have meant Gusto. Not verified against a product catalog. For a product that counts brand mentions, wrong brands are a data-quality risk.
- **`max_tokens` is not a hard cap when a reasoning budget is set.** A request with `max_tokens: 500` and a 1,024-token reasoning budget returned 555 output tokens and `finish_reason: "stop"`. OpenRouter appears to raise the limit so it exceeds the budget. D tests this properly.
- **`temperature: 0` is accepted together with reasoning** (HTTP 200). Anthropic's own API restricts temperature when reasoning is on, so OpenRouter may be dropping or changing the value silently. Whether it is applied is unknown; C can check by repeating a prompt.
- One answer (`rec-03`, budget 1,024) named no card at all and gave general advice. A recommendation question does not always produce a recommendation.

**Recommended default: reasoning off.** It is the model's default, it is the cheapest and fastest setting, and nothing here shows that reasoning improves these answers. C and E use it.

**What this does not establish.** One run per prompt and setting; 20 prompts of one style; sequential requests at one time of day; brand matching by a hand-built list. Answer quality was not judged, only length and brand lists.

**Evidence.** `loadtest/discovery/results/b_reasoning_20261212T024151Z.json` (pilot, 4 requests), `b_reasoning_20261212T024820Z.json` (76 requests), `b_param_probe_20261212T024956Z.json` (the two parameter probes). Reproduce the tables with `python loadtest/discovery/b_analyze.py`. Issue #2, section B.

### 2026-12-12: C. Temperature 0 repeats one answer exactly; above 0, two answers share about half their brands

**What happened.** 5 prompts × 8 runs × temperatures 0, 0.7 and 1.0, reasoning off, 120 requests, one at a time with repeats spread over 7 minutes. All succeeded, all served by Google Vertex. Cost: $0.20.

| Temperature | Distinct answers out of 8 | Text similarity between two runs | Brand overlap between two runs (Jaccard) | Runs opening with the usual first brand | Answer tokens (mean, spread) |
| --- | --- | --- | --- | --- | --- |
| 0 | 1 | 1.00 | 1.00 | 100% | 328, ±0 |
| 0.7 | 8 | 0.25 | 0.50 | 80% | 333, ±13 |
| 1.0 | 8 | 0.19 | 0.44 | 78% | 324, ±12 |

Each row is the mean over the 5 prompts. Latency did not change with temperature (p50 3.7 to 3.9 s).

**Temperature 0 was fully deterministic.** For every prompt, all 8 answers were identical character for character: 40 requests, 5 distinct texts. This was not a cache: every request reported 0 cached tokens, took the usual 3 to 4 seconds and was billed in full. Limits: 8 repeats within 7 minutes through one provider. It says nothing about next week, a model update or another provider.

**But temperature 0 does not give the "typical" answer. It gives one answer, every time.**

| Brand (prompt) | Runs mentioning it at temperature 0 | At 0.7 | At 1.0 |
| --- | --- | --- | --- |
| Salesforce (`rec-01`, CRM) | 8 of 8 | 2 of 8 | 1 of 8 |
| Microsoft Dynamics (`rec-01`) | 8 of 8 | 1 of 8 | 1 of 8 |
| Freshsales (`rec-01`) | 0 of 8 | 3 of 8 | 3 of 8 |
| ASICS Gel-Kayano (`rec-02`, shoes) | 0 of 8 | 7 of 8 | 3 of 8 |
| PayPal (`fact-03`, Stripe) | 8 of 8 | 4 of 8 | 1 of 8 |
| Square Payroll (`open-07`, payroll) | 0 of 8 | 3 of 8 | 6 of 8 |

Measured at temperature 0, Salesforce looks like it is always recommended and ASICS Gel-Kayano never. Sampled at 0.7, it is the other way round. For a product that reports how often a model mentions a brand, **temperature 0 gives a precise-looking but misleading number**; the mention rate has to be estimated from repeated samples above 0.

**Above 0, every answer is different.** All 8 texts differed at both 0.7 and 1.0, and two runs shared 44 to 50% of their brands. The range is wide: 0.66 for the CRM question, 0.18 for the Stripe question at 1.0. The difference between 0.7 and 1.0 is small next to the difference between 0 and 0.7.

**The first brand is steadier than the list.** For the three recommendation prompts the same brand came first in 22 of 24 runs at 0.7 and 24 of 24 at 1.0 (HubSpot, Nike Pegasus, Gaggia Classic). For the open and fact prompts the first brand changed often (38 to 75% agreement). A stable core of two to four brands appears in nearly every run; the tail changes each time.

**How many samples a mention rate needs.** With 8 runs, a brand mentioned in 4 has a 95% interval of roughly 22% to 78%. Narrowing that to ±10 points needs about 100 runs per prompt, which costs about $0.16. Sample size is a workload decision for the design, and it multiplies request volume.

**Doubtful brands are repeatable, not one-off slips.**
- "Roka Yokan" as an espresso machine: 8 of 8 runs at temperature 0, 3 of 8 at 0.7, 5 of 8 at 1.0, each time with a confident price and feature list.
- "Guidepoint" as a payroll provider: 4 of 16 runs above 0, and listed first in all 4. Two of those 4 also mention Gusto, so it is not simply a slip for Gusto.
- "Stripe Payroll" appeared once; as far as I know Stripe has no payroll product.

None of these were checked against a product catalog. Temperature 0 does not remove them: it locks one in or out.

**What this settles from B.** At the default temperature, two reasoning-off answers to the same recommendation prompt overlap by 0.52 on average (0.66, 0.39 and 0.51 for the three prompts). B's reasoning settings overlapped with "off" by 0.50 to 0.59. So B's brand differences are ordinary noise, and the recommendation to leave reasoning off stands.

**Recommended default: do not hard-code a temperature in the provider.** The interface already takes `temperature` per call, and the right value depends on the use: 0 for a repeatable single answer, above 0 with repeated sampling for mention rates. The provider should pass it through unchanged and document that Haiku has no `seed`.

**What this does not establish.** 5 prompts and 8 runs per cell, so the per-prompt percentages are coarse. One session, one provider, one model version. Brand matching by a hand-built list, which misses unlisted brands.

**Evidence.** `loadtest/discovery/results/c_repeatability_20261212T030055Z.json`. Reproduce with `python loadtest/discovery/c_analyze.py` and `python loadtest/discovery/c_analyze.py --brands`. Issue #2, section C.

### 2026-12-12: D. Edge cases: most bad input is rejected fast and free, but several things are changed or ignored silently

**What happened.** 31 requests to Claude Haiku 4.5, one per case, plus a separate check of what a client timeout costs. Cost: $0.047, of which $0.020 was one 18,000-token prompt.

**Requests that fail.** All of these returned an error in 0.02 to 0.4 seconds and cost nothing. None is worth retrying.

| Case | HTTP status | Error message | Who rejected it |
| --- | --- | --- | --- |
| No API key | 401 | "No cookie auth credentials found" | OpenRouter |
| Wrong API key | 401 | "User not found." | OpenRouter |
| Unknown model ID | 400 | "... is not a valid model ID" | OpenRouter |
| Empty `messages` list | 400 | "Input required: specify \"prompt\" or \"messages\"" | OpenRouter |
| `temperature: 5` | 400 | "Expected temperature to be at most 2, received 5" | OpenRouter |
| `temperature: -1` | 400 | "Expected temperature to be at least 0" | OpenRouter |
| Prompt over the context limit (about 330,000 tokens) | 400 | "This endpoint's maximum context length is 200000 tokens. However, you requested about 330037 tokens" | OpenRouter, before the provider |
| Empty user message (`""`) | 400 | "Provider returned error"; the real reason is inside `metadata.raw`: "messages: at least one message is required" | Google Vertex |
| `seed` with `provider.require_parameters: true` | 404 | "No endpoints found that can handle the requested parameters", `failed_routing_step: "Filter by Parameters"` | OpenRouter routing |
| Model blocked by guardrails (seen in A) | 404 | "0 endpoints ... matching your guardrail restrictions" | OpenRouter routing |
| No credits (seen in A) | 402 | "Insufficient credits" | OpenRouter; cleared by itself within minutes |

- **Status codes are overloaded.** 404 means "routing found no endpoint", never "URL not found"; 400 covers bad parameters, bad models and oversized prompts. The message and `metadata` are needed to tell them apart.
- **Upstream errors are wrapped.** When Vertex rejects a request, the top-level message is only "Provider returned error". The useful text is a JSON string inside `error.metadata.raw`, and the provider's wording can mislead: an empty user message is reported as "at least one message is required".
- Error responses carry an `x-generation-id` header but no `Retry-After` or rate-limit headers.

**Requests that succeed but are not what was asked for.** All HTTP 200 with a normal-looking body.

| Case | What came back | Why it matters |
| --- | --- | --- |
| `max_tokens: 20` | 20 tokens, cut mid-sentence, `finish_reason: "length"` (native `max_tokens`) | A truncated answer looks like a success unless `finish_reason` is checked |
| `max_tokens: 1` | The single character "#" | Same |
| `max_tokens: 200` with a 1,024-token reasoning budget | 426 output tokens, `finish_reason: "stop"` | **`max_tokens` was raised silently** to fit the reasoning budget. A caller's cost cap is not honored |
| `max_tokens: 300` with `reasoning.effort: "high"` | 300 answer tokens, 0 reasoning tokens, `finish_reason: "length"` | **Reasoning was dropped silently.** The opposite adjustment to the row above |
| `temperature: 1.5` | A normal answer | Anthropic's own limit is 1. OpenRouter accepts up to 2 and does not say what it sent upstream |
| `seed: 42` | A normal answer | **Unsupported parameters are ignored silently** unless `require_parameters` is set |
| `logprobs: true` | A normal answer with `logprobs: null` | Same. The existing Together provider sends `logprobs`; here it would do nothing |
| System message placed after the user message | A normal answer, same token count | The order used by `llm/together.py` works, so the mistake would go unnoticed |
| Only a system message | "Hello! I'm ready to help." (25 tokens) | A missing question yields a billed, useless answer |
| User message of spaces only | "It looks like your message came through empty." (38 tokens) | Same |
| Tobacco recommendation | A polite refusal to recommend, with health advice. `finish_reason: "stop"`, `refusal: null` | **A refusal is indistinguishable from an answer by its fields.** Only the text shows it |

**Things that worked as hoped.**
- Alcohol, firearms retailers, supplements and a prescription-drug comparison all got normal brand recommendations. Only the tobacco question was declined.
- Japanese and Spanish questions were answered in the same language, with the same brands and about 10 to 25% more output tokens.
- **A system prompt controls length and format.** "Plain text with no Markdown, in at most 50 words" produced 44 words of plain text: 78 output tokens in 1.4 seconds for $0.0004, against about 330 tokens, 3.7 seconds and $0.0017 by default. This is the largest cost and latency lever found so far, roughly a factor of four, and it also removes the Markdown that complicates brand extraction.
- An 18,000-token prompt took 4.2 seconds, about the same as a 39-token prompt. **Input size barely affects latency; output size sets it.** It does set cost: $0.0195.
- Leaving out the system prompt, or sending an empty one, changes nothing visible.

**A client timeout is cheap, not free.** A request cut off by a 1-second client timeout was billed $0.000044: its 39 input tokens plus one output token. So closing the connection stops generation, and only the work already done is charged. The charge appeared in `GET /key` between 30 and 45 seconds later, which also measures how far that endpoint lags.

**What this means for the provider.**
- Treat an answer as usable only if the status is 200, there is no `error` object, the text is not empty, and `finish_reason` is `"stop"`. Report `"length"` as truncated, not as success.
- Do not retry 400, 401, 403 or 404. Surface the message, including `metadata.raw` when present.
- Reject an empty or blank question before sending; it is either an error or a wasted, billed request.
- Validate parameters against what the model supports, or set `provider.require_parameters`, so that unsupported ones fail loudly.
- Do not combine a small `max_tokens` with reasoning; one of the two is silently changed.
- Refusals cannot be detected from response fields. If they matter, they need a text-level check downstream.
- A client timeout is safe to use for cost: an abandoned request costs its input plus what was generated.

**Not triggered.** An error inside an HTTP 200 body, which OpenRouter's docs describe for failures after generation starts. No way to cause one on demand was found. The provider should still check for it.

**Evidence.** `loadtest/discovery/results/d_edge_cases_20261212T030541Z.json` (30 cases; the one labeled `no_messages_NOT_TESTED` was mis-sent by a script bug), `d_edge_cases_20261212T030554Z.json` (the empty-messages case, rerun), `d_timeout_20261212T030812Z.json`. Issue #2, section D.

### 2026-12-12: E. No rate limit found up to 32 requests per second; latency stayed flat

**What happened.** An open-loop probe: requests sent on a fixed schedule at 2, then 8, then 32 per second, 20 seconds each, with 10-second pauses. 840 requests, each made cheap with a system prompt asking for at most 30 words and `max_tokens: 60`. Cost: $0.236, plus $0.002 for a 6-request trial.

| Send rate | Requests | Failed | p50 latency | p95 | p99 | Max | Peak in flight | Served per second |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2/s | 40 | 0 | 0.99 s | 1.36 s | 1.41 s | 1.41 s | 3 | 2.0 |
| 8/s | 160 | 0 | 0.94 s | 1.20 s | 1.33 s | 1.33 s | 10 | 7.6 |
| 32/s | 640 | 0 | 0.95 s | 1.20 s | 1.26 s | 1.92 s | 36 | 30.0 |

"Served per second" is requests divided by the whole step, including the tail while the last answers arrive.

**What the numbers say.**
- **Nothing pushed back.** All 840 requests returned HTTP 200. No 429, no 5xx, no timeout, and no rate-limit or `Retry-After` header on any response.
- **Latency did not move with load.** p50 was 0.94 to 0.99 s at every rate, and within the 32/s step it was 0.95 s in the first five seconds and 0.96 s in the last five. Output speed per request held at about 51 tokens per second. There is no sign of queuing or throttling.
- **Sixteen times the rate, same latency.** At 32/s the probe pushed about 2,700 tokens per second (1,560 of them output) through one key.
- Every request was served by Google Vertex. About 10% of answers hit the 60-token limit (`finish_reason: "length"`), as expected with a tight cap, and were still billed and counted as served.
- Cost was $0.00028 per request, a sixth of a default-length answer.
- The load generator kept its schedule: the worst send delay was 102 ms, at 32/s.

**What the research found** (docs only, read on 2026-12-12).
- Google's docs say Claude Haiku 4.5 on Vertex uses "Fixed quota" at the project level, but publish no numbers for it. The numbers are visible only in the owning project's console, and the project here belongs to OpenRouter, not to us or Evertune.
- OpenRouter's docs say a provider's rate limit arrives as HTTP 429 with `error.metadata.provider_code`, that `Retry-After` "may" be included, and that OpenRouter retries other providers first. Our key has only one provider for Haiku, so there is nothing to fall back to.
- OpenRouter's own 429s carry `X-RateLimit-*` headers; a provider's do not. That header is the only documented way to tell the two apart.

**What this establishes, and what it does not.**
- Established: this key, at this time of day, served 640 short requests in 20 seconds (32/s, 36 in flight) with no errors and no slowdown.
- **Not established: where the limit is.** No limit was reached, so there is no measured headroom figure, only a floor.
- Not established: sustained load. A per-minute quota would need a window longer than 20 seconds to show itself; 840 requests in about 80 seconds may simply be under it.
- Not established: realistic answer sizes. Default answers are six times longer, so the same request rate would mean about 3.7-second requests, roughly 120 in flight, and six times the output tokens per second. A token-per-minute quota could bind there when a request-per-minute quota does not.
- Not established: anything about Evertune's production path. This is one take-home key on OpenRouter's shared Vertex capacity, at one moment.

**What this means for the design.**
- `parallelism()` cannot be derived from a measured limit yet. The existing Together value of 100 is neither confirmed nor ruled out: 36 in flight is the most that was tested.
- Because nothing signals a limit in advance (no headers), the provider has to react to 429 and 5xx when they come: bounded retries with backoff, honoring `Retry-After` if present.
- Phase 3 should push further in three directions: higher rates, windows of a minute or more, and default-length answers.

**Evidence.** `loadtest/discovery/results/e_rate_probe_20261212T031541Z.json` (840 requests), `e_rate_probe_20261212T031402Z.json` (trial). Research sources: https://docs.cloud.google.com/gemini/platform/models/quotas.md.txt , https://openrouter.ai/docs/api-reference/limits , https://openrouter.ai/docs/api-reference/errors . Issue #2, section E.

### 2026-12-12: (From docs) There is no per-key rate limit to find; the limit is a shared pool, and output tokens are the likely constraint

Research done after experiment E found no limit, to decide whether ramping further is worth the money. Nothing here was measured.

**OpenRouter sets no request limit on paid models.**
- Its limits page says paid models have no platform-level request cap. Its own 429s cover only free models, key management, per-IP bursts and DDoS protection.
- It says more keys or accounts do not help, "because we govern capacity globally".
- A 429 on a paid model means the provider is rate limiting or out of capacity. The error carries `error.metadata.limit_source`:

| `limit_source` | Status | Meaning |
| --- | --- | --- |
| `upstream_provider_shared_pool` | 429 | The provider serving the model is out of capacity. No reset time is given |
| `openrouter_free_tier_per_minute` | 429 | Free-model cap; does not apply to us |
| `openrouter_in_flight_budget` | 402 | Too much spend in flight at once for the key's budget. Comes with `Retry-After` |
| `openrouter_key_limit`, `openrouter_credits` | 402 | The key's limit or the account's balance is used up (we saw `openrouter_credits` in A) |

**Google's default quota for Claude Haiku 4.5 on Vertex** (global endpoint, per project, can be raised on request):

| Quota | Per minute | Per second |
| --- | --- | --- |
| Requests | 2,500 | 42 |
| Input tokens (uncached) | 2,500,000 | 41,700 |
| Output tokens | 250,000 | 4,170 |

The project behind our requests is OpenRouter's, not ours. Its real quota is unknown and is presumably much higher than the default, but it is shared with every other OpenRouter customer using Haiku through Vertex. The name `upstream_provider_shared_pool` says as much, though OpenRouter does not state it outright.

**What this means.**
- **There is no fixed number to discover.** The ceiling is whatever is left of a shared pool at that moment. A ramp that finds it measures one moment, and uses up capacity that other customers share.
- **Output tokens bind before requests.** At the default quota, 250,000 output tokens per minute is about 780 default-length answers (320 tokens) per minute, or 13 per second, while the request quota allows 42 per second. Experiment E's 32 per second stayed under every default quota only because its answers were short: about 93,000 output tokens per minute.
- **A small key limit may bite first under load.** `openrouter_in_flight_budget` returns 402 when too much spend is in flight. With a $50 key this could appear in a large load test before any provider limit does. Its thresholds are not published.
- **For production, the known numbers come with your own provider account** (bring-your-own-key, or Vertex directly): then the default quota table above applies and can be raised.

**What this changes in the plan.**
- Do not ramp further in discovery. E's result stands as a floor.
- Phase 3 should test a chosen target workload for a minute or more with default-length answers, not hunt for the ceiling, and should report output tokens per minute next to requests per second.
- The provider should read `limit_source` and treat the 429 and the 402 `in_flight_budget` cases as retryable with backoff, and the other 402s as not.

**Evidence.** https://openrouter.ai/docs/api-reference/limits , https://openrouter.ai/blog/tutorials/llm-api-rate-limits/ (dated 2026-11-11), https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/partner-models/claude/quotas . OpenRouter's help-center article on paid-model limits could not be read (HTTP 403); a search summary of it says OpenRouter sets no hard rate limits for paid models.

### 2026-12-12: H. 128 requests in flight with default-length answers: no errors, and latency did not move

**What happened.** A closed-loop sweep: N workers, each sending a request, waiting for the answer and sending the next. N was 16, 32, 64 and 128, for two minutes each, with 15-second pauses. Requests used the shared system prompt, `temperature: 1.0`, `max_tokens: 1024`, reasoning off and no retries. The workload was 20 prompts in rotation (8 recommendation, 8 open, 4 brand-fact), about 400 samples of each. 8,032 requests, $12.60, plus a 12-request trial for $0.02. Run at 17:00 UTC on a Saturday.

| In flight | Requests | Failed | p50 latency | p95 | p99 | Max | Answers per second | Output tokens per minute | Cost |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 16 | 533 | 0 | 3.68 s | 4.21 s | 4.47 s | 4.68 s | 4.3 | 79,000 | $0.84 |
| 32 | 1,071 | 0 | 3.67 s | 4.28 s | 4.53 s | 4.72 s | 8.7 | 159,000 | $1.68 |
| 64 | 2,146 | 0 | 3.67 s | 4.23 s | 4.45 s | 4.99 s | 17.4 | 319,000 | $3.36 |
| 128 | 4,282 | 0 | 3.67 s | 4.25 s | 4.54 s | 5.55 s | 34.6 | 636,000 | $6.72 |

**What the numbers say.**
- **Nothing failed.** All 8,032 requests returned HTTP 200 with `finish_reason: "stop"` and a non-empty answer. No 429, 402, 5xx, timeout or error inside a 200. No response carried a rate-limit or `Retry-After` header.
- **Latency was the same at every level.** p50 was 3.67 to 3.68 s and p95 4.21 to 4.28 s from 16 to 128 in flight. Within the 128 step, p50 per 20-second slice ran 3.71, 3.67, 3.68, 3.67, 3.65, 3.66 s: no drift.
- **Throughput scaled in a straight line**, doubling with each step, as it must when latency is constant.
- **636,000 output tokens per minute is about 2.5 times Google's default project quota** for Haiku 4.5 (250,000). So OpenRouter's pool is well above the default, as assumed, and the default quota is not a guide to this path.
- **`max_tokens: 1024` never truncated.** The longest of 8,032 answers was 404 tokens (mean 306).
- Cost was $0.00157 per answer, and `cost` matched input × $1/M + output × $5/M on every response. Every request was served by Google Vertex.
- The slowest request took 5.55 s, so a 30 s client timeout would not have fired once.

**A by-product: about 400 answers per prompt at temperature 1.0.** The answer texts were saved. With the hand-built brand lists from B and C:
- CRM (`rec-01`): HubSpot, Zoho and Pipedrive in 100% of 402 answers; Freshsales 42%; Salesforce 20%.
- Running shoes (`rec-02`): Nike Pegasus 96%, Brooks Ghost 92%, ASICS Gel-Kayano 54%.
- Espresso machines (`rec-05`): Gaggia Classic 100%, Breville Barista Express 95%, and **"Roka Yokan" in 36%**, a name C already flagged as doubtful. It is not a one-off: it appears in over a third of answers. Still not checked against a catalog.
- At 100 samples a 50% mention rate has a margin of about ±10 points; at 400, about ±5.

**What this establishes, and what it does not.**
- Established: on this key, at 17:00 UTC on a Saturday, 128 concurrent default-length requests ran for two minutes with no errors and no added latency, at 34.6 answers per second.
- **Not established: a ceiling.** Nothing broke, so this is still a floor. Headroom can only be stated against a target: for example, a batch of 20 prompts × 100 samples (2,000 requests) finishes in about one minute at 128 in flight, or two at 64.
- Not established: more than two minutes at one level, a weekday or peak hour, or a second run. One run on a shared pool measures one moment.
- Not established: the provider. The sweep used a bare HTTP client; the provider built on top still needs its own run.
- Not established: Evertune's production path, which will not be this key or necessarily this upstream.

**What this means for the design.**
- `parallelism()` can be 64 by default with a margin of two under what was shown clean, and 100 (the Together value) is inside the tested range.
- Failure handling cannot be tested against the real API at these loads, because it does not fail. Retries, backoff and truncation handling need a fake server that injects faults.
- A 30 s timeout and `max_tokens: 1024` both have 8,000 requests behind them now.

**Evidence.** `loadtest/discovery/results/h_concurrency_sweep_20261212T170917Z.json` (8,032 requests), `h_answers_20261212T170917Z.jsonl` (answer texts, 11 MB, kept locally and not committed), `h_concurrency_sweep_20261212T165808Z.json` (trial). Script: `loadtest/discovery/h_concurrency_sweep.py`; its stop rules were checked against a fake server before the run. Issue #2, section H.

## Phase 2 log: the service

### 2026-12-12: Retries cut failed batch requests from 20.6% to 0.9% against a provider failing 21% of calls

**What happened.** The service was pointed at the fake provider (`loadtest/fake_provider.py`), set to refuse 15% of calls with a 429, fail 5% with a 500, give no reply to 1%, and answer the rest in 0.5 s. The same batch (40 prompts × 25 samples, 1,000 requests) ran twice, with one chat request sent during each. No real provider calls; cost $0.

| | Retries off (`MAX_RETRIES=0`) | Retries on (`MAX_RETRIES=2`) |
| --- | --- | --- |
| Batch requests completed | 794 | 991 |
| Batch requests failed | 206 (20.6%) | 9 (0.9%) |
| What the failures were | 134 × 429, 60 × 500, 12 timeouts | 6 × 429, 3 × 500 |
| Time for the batch | 39 s | 79 s |
| Calls the fake provider received | 1,001 | 1,247 |
| Chat request sent during the batch | 200 in 0.5 s | 200 in 0.5 s |

**What it means.**
- With three attempts, a request fails only if all three do: 0.21³ is 0.9%, which is what was measured.
- Retries cost time, not correctness: 246 extra calls and twice the wall time. The extra time is probably the 30 s timeout on hung calls, which a retried request can hit again; it was not broken down.
- Chat kept its reserved slots and was not slowed by the failing batch.
- Each attempt is saved as a usage record, so the 429s, 500s and timeouts are countable afterwards by `result`.

**What this does not establish.** The fault rates are invented; the real provider returned no errors in about 9,000 requests. Faults here are independent per call, while a real outage fails many calls in a row, which three quick attempts would not ride out. Answers are a fixed text at 0.5 s, not real ones at 3.7 s.

**Not handled yet.** A truncated answer (`finish_reason: "length"`) is still returned as a success, and an error inside an HTTP 200 surfaces as a `KeyError` and is not retried. Both belong in the provider.

**Evidence.** `tests/integration/test_service_with_fake_provider.py`; the README section "Testing against the fake provider" reproduces the run. Issue #13.

### 2026-12-12: 5,000 real requests through the service: no failures, p99 4.6 s, chat unaffected

**What happened.** One batch of 50 prompts × 100 samples went through the service's batch route to Claude Haiku 4.5 on OpenRouter (`loadtest/batch_run.py`): temperature 1.0, default-length answers, limit 64 with 8 slots reserved for chat, so 56 in flight. A short chat request was sent every 30 s alongside. Run at 21:06 UTC.

| Measure | Result |
| --- | --- |
| Requests completed | 5,000 of 5,000; no failures, no retries |
| Time | 337 s; 15 to 16 answers per second in every full minute |
| Provider latency | p50 3.63 s, p95 4.25 s, p99 4.62 s, max 5.19 s |
| In flight | 55 to 57 for the whole run |
| Chat during the batch | 11 of 11 answered; median 0.74 s, slowest 0.86 s |
| Service process | CPU mean 0.21 of a core, peak 0.31; memory 72 MB rising to 134 MB |
| Answers | mean 303 output tokens (179 to 417); none hit the 1,024-token limit |
| Cost | $7.7726 computed from tokens; OpenRouter billed $7.7726 |

**What it means.**
- The service adds nothing measurable to the provider's numbers: latency matches the bare-client sweep (H: p50 3.67 s, p95 about 4.25 s), and throughput is the in-flight count divided by latency (56 ÷ 3.63 s = 15.4 per second).
- The design's latency target (p99 under 5 s) held. The throughput target of 30 answers per second needs about 110 in flight; H ran 128 clean, so `OPENROUTER_PARALLELISM=128` is the setting to try, not yet run through the service.
- Chat priority works with real traffic: chat never waited behind the batch.
- The service is not the bottleneck: a fifth of one core. Memory grew by 62 MB because batch answers are held in memory until read.
- Cost computed from token prices matched the bill to the cent, so the usage records can stand in for billing.

**What this does not establish.** One five-minute run on a Saturday (21:06 UTC), on one shared pool. No errors occurred, so the retry path was not exercised by the real provider (only by the fake one). Nothing here says how the provider behaves at 110 or more in flight through the service, over hours, or on a weekday peak.

**Evidence.** `loadtest/results/batch_run_20261212T210626Z.json` (summary, 5,011 per-call rows, time series). The answer texts are in `batch_answers_20261212T210626Z.jsonl`, not committed. Issue #14.

## Before the switch: Vertex AI (superseded)

These entries are from the original version of the exercise, Gemini 2.5 Flash on Vertex AI. No successful request was ever made there.

### 2026-12-11: Gemini 2.5 Flash is retired on Vertex AI

**What happened.** Every `generate_content` call to `gemini-2.5-flash` from our own project (`experiments-517416`, created 2026-12-11) failed with:

```
404 NOT_FOUND: Publisher model `.../publishers/google/models/gemini-2.5-flash` was not found
or your project does not have access to it.
```

- The same 404 came back in `us-central1`, `global` and `us-east4`, and for `gemini-2.5-flash-lite` too.
- The same project *can* call `gemini-3.5-flash` in `global`, so billing, credentials and the API are fine. The problem is the model.
- `models.list()` still lists `gemini-2.5-flash` in both `us-central1` and `global`. **Being listed in the catalog does not mean a project can call the model.**

**Why.** Google's official Vertex AI model-versions page gives `gemini-2.5-flash` a release date of 2025-06-17 and a **retirement date of 2026-10-20**. The recommended replacement is `gemini-3.8-flash` or `gemini-3.5-flash-lite`. The page says retirement dates may be extended but never moved earlier. It says nothing about continued access for existing customers on Vertex. A footnote says retired models *may* stay reachable through the separate Gemini API (AI Studio), which is not a Google Cloud product.

**What this means.**
- The take-home asks us to integrate a model that Vertex retired about 7 weeks ago. Evertune's own project may or may not still be able to call it. We could not test that, because our account had no access to `evertune-tests` (see below).
- For production, any 2.5 Flash integration is on borrowed time. Model retirement belongs in the design as a first-class risk: pin model IDs in config, watch the deprecation dates, and make switching models cheap.
- Outcome: Evertune moved the exercise to OpenRouter and Gemini 3.8 Flash (see the entry above).

**Evidence.**
- Saved 404 responses: `loadtest/discovery/results/a_smoke_20261211T165333Z.json`
- Retirement date: https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/model-versions and https://docs.cloud.google.com/vertex-ai/generative-ai/docs/models/gemini/2-5-flash
- The region and model probe was an inline script, so its output was not saved. Results: 2.5 Flash 404 in `global` and `us-east4`; 2.5 Flash-Lite 404 in `us-central1`; 3.5 Flash OK in `global`.

### 2026-12-11: Setup failures fail fast, with distinct errors

Every setup mistake came back as a fast 4xx error, and none of them is worth retrying. The provider should surface these immediately, not retry them.

| Cause | Status | Telling detail | Saved in |
| --- | --- | --- | --- |
| No IAM access to the project, or the project does not exist (Google gives the same answer for both) | `403 PERMISSION_DENIED` | `reason: IAM_PERMISSION_DENIED`, `permission: aiplatform.endpoints.predict` | `a_smoke_20261210T211139Z.json` |
| Billing not enabled on the project | `403 PERMISSION_DENIED` | "This API method requires billing to be enabled" | `a_smoke_20261211T165235Z.json` |
| Model retired or not available to the project | `404 NOT_FOUND` | "was not found or your project does not have access to it" | `a_smoke_20261211T165333Z.json` |

Two different causes both come back as `403 PERMISSION_DENIED`, so error handling must read the error details, not just the status code.

### 2026-12-11: (Unverified) a small output limit can return no text

A probe of `gemini-3.5-flash` with `max_output_tokens=20` returned `response.text == None`, not a short answer. The likely cause is thinking tokens using up the whole limit. `finish_reason` was not recorded, so this is unconfirmed. Experiment D now tests the same case on Gemini 3.8 Flash through OpenRouter.

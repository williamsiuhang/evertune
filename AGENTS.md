# AGENTS.md

Instructions for AI coding agents (and humans) working in this repo. Read this file before making any change.

## What this project is

A Python LLM vendor integration layer. Every provider implements the `LLM` interface in `llm/llm.py`. The current goal is to add **a model accessed through [OpenRouter](https://openrouter.ai/docs/quickstart)** as a provider and to investigate, with load tests and observability, how the integration behaves under realistic load. The README lists the models the supplied key allows; the tracker issue records which one the owner chose.

The existing `Together` provider (`llm/together.py`) is a reference for the interface. It is not a template to copy: deviate from it when the chosen model or OpenRouter needs something different, and record why.

## The four sources of truth

| Source | Location | It answers |
| --- | --- | --- |
| System design | `docs/design/` | *What* we build and *how the parts connect* |
| Issue board | GitHub issues (see "Issue workflow") | *What we are doing now*, why, and what we decided |
| Tests | `tests/` | *Whether it still works* |
| Findings log | `docs/findings.md` | *What we learned* (feeds the final write-up) |

If these disagree, stop and tell the user. Do not settle the conflict silently.

## 0. Project phases

The work runs in four phases. The tracker issue shows which phase is current.

| Phase | Goal | Rules that apply |
| --- | --- | --- |
| 0. Discovery | Learn how the chosen model on OpenRouter actually behaves, before designing for it | Discovery rules below |
| 1. Design | The owner writes the system design in `docs/design/`, using what discovery found | Agents suggest; the owner decides |
| 2. Build | Grow the system one component at a time, starting from a naive provider. Measure the workload after each step, so every component has a number that justifies it | All sections of this file |
| 3. Load test and write-up | Run the full load tests and write up the results | All sections of this file |

### Discovery rules (phase 0)

Discovery runs before the design exists, so it is exempt from the design-first rule (section 1) and the test-driven rule (section 3). Everything else still applies.

- **Code location:** quick scripts go in `loadtest/discovery/`, one file or folder per experiment, named after its section in the discovery issue (`loadtest/discovery/b_thinking_budget.py`). Experiment code is throwaway: never import it from `llm/`, `service/`, `tests/` or the rest of `loadtest/`. If something in it proves useful, rebuild it properly in phase 2.
- **Experiments live in one discovery issue** ([#2](https://github.com/williamsiuhang/evertune/issues/2)), labeled `experiment`, with one section per experiment. Open a separate issue only for an experiment too large to share it. Each section contains:
  - **Question**: what we want to learn, in one sentence.
  - **Method**: the prompts, parameters, sample sizes and concurrency.
  - **Budget**: the number of requests and a rough cost.
  - **Result**: a comment of a few bullets, headed with the experiment's name: the headline numbers and the decision they lead to. The full tables go in `docs/findings.md`.
- **Ask before you run it.** Every experiment calls the real OpenRouter API and spends from the allowance (section 6). Before running, state the budget from the issue and wait for the owner's go-ahead.
- **Keep results reproducible.** Record the model ID, the upstream provider OpenRouter routed to, the parameters, and the date and time of each run. Write raw results to `loadtest/discovery/results/`, and summarize them in `docs/findings.md`.
- **Use small runs.** Discovery answers questions; it does not prove scale. A few hundred requests in total across all experiments is the target. Scale belongs to phase 3.

## 1. The design comes first

`docs/design/` holds the system design that the owner maintains. It includes:

- functional requirements
- non-functional requirements (throughput, latency, error budget, cost)
- out-of-scope items
- core entities
- API design
- the architecture diagram (Excalidraw source and an exported image)
- deep dives and tradeoffs for selected components

Rules (from phase 1 onward):

- **Implementation follows the design.** Before starting work, read the parts of the design that the task touches. Name the design section in the issue.
- **Do not change the architecture without approval.** Examples of changes that need approval: adding or removing a component, changing how components talk to each other, changing an entity or an API contract, adding a dependency on an external service.
- **Suggest, then wait.** If the design looks wrong, incomplete or impractical, say so. Open an issue labeled `design-change` with:
  - what is wrong
  - the change you propose
  - the tradeoffs
  - the affected components

  Then stop work on that part. The owner updates the diagram and design doc first, and implementation continues after that.
- **Edit only text, never the diagram.** Agents may fix typos or factual errors in the design text, as long as the meaning stays the same. The diagram and the design decisions belong to the owner.
- **If the design is missing or silent** on something you need, ask. Do not invent architecture.

## 2. Issue workflow

The GitHub issue board is the project's memory. Use it as context before you start and as a record when you finish.

- **Where:** the private repo [williamsiuhang/evertune](https://github.com/williamsiuhang/evertune), which is the `origin` git remote. The `upstream` remote is Evertune's original take-home repo: never push to it or open issues there.
- **Tracker issue.** [#1](https://github.com/williamsiuhang/evertune/issues/1) holds:
  - the chosen model
  - a checklist that links every feature issue, in build order
  - a link to the design doc

  Keep the checklist current.
- **One issue per meaningful unit of work.** Combine small, closely related changes into one issue, and split work only when the pieces can be done, reviewed or closed separately. Do not open an issue for a change a few lines long; mention it in the issue it belongs to. (Experiments use the format in "Discovery rules" instead.) Before writing code, find the issue for the work. If there is none, create one and add it to the tracker. Each issue contains:
  - **Goal**: one or two sentences.
  - **Design reference**: the section or component in `docs/design/`.
  - **Acceptance criteria**: testable statements.
  - **Test plan**: the unit and integration tests to add or run.
  - **Dependents**: the components that use this one, so their tests run too.
- **Keep issues short.** An issue body is a goal, a short checklist and links. A comment is a few bullets: the headline number, the decision, and a pointer to the detail. Tables, reasoning and evidence go in `docs/findings.md` or the design doc, not in the issue.
- **Record decisions as you go.** Post a comment on the issue whenever you:
  - choose between options (record each option, the choice and the reason)
  - discover a surprise about the model or OpenRouter (also add it to `docs/findings.md`)
  - change the scope of the issue
- **Close with a summary.** When the work is done, comment with what changed, the test results, and any follow-ups. Each follow-up becomes a new issue.
- **Labels:** `tracker`, `experiment`, `feature`, `bug`, `test`, `load-test`, `observability`, `design-change`, `finding`, `docs`.
- **Branches and commits:**
  - Branch per issue: `<issue-number>-<short-slug>`.
  - Commit messages reference the issue (`#12`). PRs use `Closes #12`.
  - **No AI attribution.** Never add an AI tool as author or co-author: no `Co-Authored-By` trailer, no "Generated with" line, in commits or PRs. The owner is the only author.
  - Do not push or open a PR until the owner asks.

## 3. Test-driven workflow

Write tests along with the code, not after it.

1. **Test first where practical.** Write or extend a failing test that captures the acceptance criteria, then make it pass.
2. **Every feature ships with unit tests.** If you change behavior, update its tests in the same change.
3. **After any edit, run:**
   - the unit tests of the component you changed, **and**
   - the tests of every component that depends on it, its *dependents*.

   To find dependents:
   - use the dependency list in the component's issue
   - check the component diagram in `docs/design/`
   - search for importers, for example `grep -rn "from llm.openrouter" --include=*.py .`
4. **Run the full offline suite before you call an issue done.**
5. **Report results honestly.** Paste the test command and its pass/fail summary in the issue. Never skip or weaken a failing test to make the suite green. If a test is wrong, fix it and explain why in the issue.

### Test layout and markers

```
tests/
  unit/          # fast, no network; OpenRouter is faked or mocked
  integration/   # several real components together; OpenRouter still faked
  live/          # calls the real OpenRouter API: spends the allowance
loadtest/        # fake provider, load-test harness and scenarios (not part of pytest runs)
  discovery/     # phase 0 discovery scripts (throwaway, untested by design)
```

- Use `pytest` with `pytest-asyncio`; providers are async.
- Mark tests that hit the real API with `@pytest.mark.live`. They are excluded by default. Run them only when the owner asks or the issue calls for them, and keep their request counts small.

### Commands

```bash
pytest tests/unit tests/integration          # default offline suite
pytest tests/unit/test_openrouter.py         # one component
pytest -m live tests/live                    # real OpenRouter calls (ask first)
```

## 4. Documentation for maintenance

Write documentation for a future maintainer who was not in the room.

- **Module docstring** at the top of every module: what it does and where it sits in the design (the component name from the diagram).
- **Docstrings on public classes and functions:** purpose, arguments, return value, raised errors, and any behavior a caller could trip on, such as retries, timeouts or empty responses.
- **Comments explain *why*, not *what*.** Comment non-obvious choices such as retry or backoff values, concurrency limits, rate-limit assumptions and model quirks. Link the issue or finding that justifies each one, for example `# see #14`.
- **Name the source of every magic number.** Examples: concurrency limits, timeouts, token budgets. Use a named constant and give the load-test result or doc it came from.
- **Do not leave stale docs.** When you change behavior, update the docstrings, this file, and `CONTRIBUTING.md` in the same change. `README.md` is Evertune's original text: leave it unchanged.
- **`CONTRIBUTING.md`** covers setup (API key, env vars), how to run the tests, and how to run the load tests.

## 5. Findings log (`docs/findings.md`)

The final deliverable is a write-up of what we learned, so collect material as you go. Add an entry whenever you find:

- a quirk or failure mode of the model or OpenRouter (for example 429s, empty or blocked responses, reasoning-token behavior, provider routing)
- a parameter that mattered and how much it mattered
- a load-test result: the setup, the numbers, and what they mean
- something you tried that did not work

Entry format: date, a short title, what happened, the evidence (numbers, logs, a test), and the related issue number.

## 6. Load tests and observability

- Load tests live in `loadtest/`. Each scenario states:
  - the workload (prompt mix, concurrency ramp, duration)
  - the metrics recorded
  - where the results are written
- Results are raw data plus a short summary in `docs/findings.md`. Commit the summaries. Commit raw data only if it is small.
- The observability component follows the design doc like any other component. The provider and the load-test harness report through it, so the numbers in the write-up and in production come from the same place.
- **Ask before any run that sends real traffic.** Evertune supplied an OpenRouter key with **$50 in total across all models and no reset**. Do not spend the owner's own money. Before running a live test, state its size: the number of requests, the concurrency, a rough cost, and how much of the allowance is left.

## 7. Secrets and environment

- Authenticate with the supplied key in the `OPENROUTER_API_KEY` environment variable, sent as a Bearer token to `https://openrouter.ai/api/v1`. Never put the key in source control, logs, saved results, or the submission. Never commit `.env` files.
- Use synthetic or public inputs only: no confidential or customer data.
- Configuration (model ID, base URL) comes from environment variables. List each one in `CONTRIBUTING.md`.
- Python dependencies go in `requirements.txt` with pinned versions.

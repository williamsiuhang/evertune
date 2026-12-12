"""Analyze experiment B's saved runs (issue #2, section B). Sends no requests.

Reads every loadtest/discovery/results/b_reasoning_*.json, so a pilot run and the
main run are combined. Prints, per reasoning setting: latency, token counts
and cost; then how the brands mentioned change between settings.

Brand detection is a plain case-sensitive search for the names listed in
loadtest/discovery/brands.json, which were collected by hand from these answers.
It is good enough to compare settings with each other; it is not a general
brand extractor, and it misses any brand not in the list.

Usage:
    python loadtest/discovery/b_analyze.py
    python loadtest/discovery/b_analyze.py --candidates   # list capitalized names per prompt, to help build brands.json
"""

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict

from common import EXPERIMENTS_DIR, RESULTS_DIR, chat_outcome

BRANDS_FILE = EXPERIMENTS_DIR / "brands.json"
SETTING_ORDER = ["off", "budget_1024", "budget_4096", "effort_high"]


def load_rows() -> list[dict]:
    """One flat row per request, from every saved B run."""
    rows = []
    for path in sorted(RESULTS_DIR.glob("b_reasoning_*.json")):
        for result in json.loads(path.read_text())["results"]:
            row = chat_outcome(result)
            row.update(prompt_id=result["prompt_id"], setting=result["setting"], latency_s=result["latency_s"])
            rows.append(row)
    return rows


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile. With 20 values, p95 is the 19th smallest (the second largest)."""
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * q // 100))  # ceil without importing math
    return ordered[int(rank) - 1]


def brands_in(text: str, names: list[str]) -> list[str]:
    """Brands from `names` found in `text`, ordered by first appearance.

    A name found inside a longer listed name at the same place is dropped, so
    "Google Pay" does not also count as "Google". Spelling variants that
    differ only in case count once.
    """
    spans = []
    for name in names:
        for match in re.finditer(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", text):
            spans.append((match.start(), match.end(), name))
    standalone = [
        (start, name) for start, end, name in spans
        if not any(s <= start and end <= e and (e - s) > (end - start) for s, e, _ in spans)
    ]
    ordered, seen = [], set()
    for _, name in sorted(standalone):
        if name.lower() not in seen:
            seen.add(name.lower())
            ordered.append(name)
    return ordered


def print_candidates(rows: list[dict]) -> None:
    """Capitalized words and phrases per prompt, with how many answers contain each."""
    by_prompt = defaultdict(Counter)
    for row in rows:
        if row["ok"]:
            names = set(re.findall(r"\b[A-Z][A-Za-z0-9+&'.-]*(?: [A-Z0-9][A-Za-z0-9+&'.-]*){0,2}", row["text"]))
            by_prompt[row["prompt_id"]].update(names)
    for prompt_id, counts in by_prompt.items():
        print(prompt_id, ", ".join(f"{name} ({n})" for name, n in counts.most_common(60)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--candidates", action="store_true")
    args = parser.parse_args()
    rows = load_rows()
    if args.candidates:
        print_candidates(rows)
        return

    print(f"{len(rows)} requests, {sum(not r['ok'] for r in rows)} failed, "
          f"${sum(r.get('cost_usd') or 0 for r in rows):.4f} total cost\n")

    print(f"{'setting':<12} {'n':>3} {'p50 s':>6} {'p95 s':>6} {'max s':>6} {'in':>5} {'out':>6} {'reason':>7} "
          f"{'answer':>7} {'$/req':>9} {'tok/s':>6}")
    by_setting = defaultdict(list)
    for row in rows:
        if row["ok"]:
            by_setting[row["setting"]].append(row)
    for name in SETTING_ORDER:
        group = by_setting[name]
        if not group:
            continue
        lat = [r["latency_s"] for r in group]
        mean = lambda key: statistics.mean(r[key] for r in group)
        answer = statistics.mean(r["completion_tokens"] - r["reasoning_tokens"] for r in group)
        speed = statistics.mean(r["completion_tokens"] / r["latency_s"] for r in group)
        print(f"{name:<12} {len(group):>3} {statistics.median(lat):>6.2f} {percentile(lat, 95):>6.2f} {max(lat):>6.2f} "
              f"{mean('prompt_tokens'):>5.0f} {mean('completion_tokens'):>6.0f} {mean('reasoning_tokens'):>7.0f} "
              f"{answer:>7.0f} {mean('cost_usd'):>9.6f} {speed:>6.1f}")

    print("\nreasoning tokens per setting: min / median / max")
    for name in SETTING_ORDER[1:]:
        tokens = [r["reasoning_tokens"] for r in by_setting[name]]
        if tokens:
            print(f"  {name:<12} {min(tokens):>5} / {statistics.median(tokens):>6.0f} / {max(tokens):>5}")
    print("finish reasons:", dict(Counter((r["setting"], r["finish_reason"]) for r in rows if r["ok"])))

    if not BRANDS_FILE.exists():
        print("\nNo brands.json yet; run with --candidates to build it.")
        return
    lexicon = json.loads(BRANDS_FILE.read_text())
    mentions = {(r["prompt_id"], r["setting"]): brands_in(r["text"], lexicon[r["prompt_id"]]) for r in rows if r["ok"] and r["prompt_id"] in lexicon}
    prompt_ids = sorted({p for p, _ in mentions}, key=lambda p: [r["prompt_id"] for r in rows].index(p))

    print("\nBrands vs. the 'off' answer to the same prompt (Jaccard = shared brands / all brands in either):")
    print(f"{'setting':<12} {'brands':>7} {'Jaccard':>8} {'same first':>11} {'same top 3':>11}")
    for name in SETTING_ORDER:
        counts, jaccards, same_first, same_top3, compared = [], [], 0, 0, 0
        for p in prompt_ids:
            base, other = mentions.get((p, "off")), mentions.get((p, name))
            if base is None or other is None:
                continue
            counts.append(len(other))
            if not base and not other:
                continue
            compared += 1
            jaccards.append(len(set(base) & set(other)) / len(set(base) | set(other)))
            same_first += base[:1] == other[:1]
            same_top3 += base[:3] == other[:3]
        if counts:
            print(f"{name:<12} {statistics.mean(counts):>7.1f} {statistics.mean(jaccards):>8.2f} "
                  f"{same_first:>6}/{compared:<4} {same_top3:>6}/{compared:<4}")

    print("\nFirst three brands per prompt and setting:")
    for p in prompt_ids:
        print(f"  {p}")
        for name in SETTING_ORDER:
            if (p, name) in mentions:
                print(f"    {name:<12} {mentions[(p, name)][:3]}  (+{max(0, len(mentions[(p, name)]) - 3)} more)")


if __name__ == "__main__":
    main()

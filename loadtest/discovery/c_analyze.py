"""Analyze experiment C's saved runs (issue #2, section C). Sends no requests.

For each temperature, over the repeats of each prompt:
- how many distinct answers there were, and how similar the texts are
- how much the brand sets overlap between two runs (mean pairwise Jaccard)
- how often the most common first-mentioned brand comes first
- the spread in answer length

Brand detection uses loadtest/discovery/brands.json, as in b_analyze.py, with the
same limits: a hand-built list, good for comparing runs with each other.

Usage:
    python loadtest/discovery/c_analyze.py
    python loadtest/discovery/c_analyze.py --brands   # per-prompt table of how many runs mention each brand
"""

import argparse
import difflib
import itertools
import json
import statistics
from collections import Counter, defaultdict

from b_analyze import BRANDS_FILE, brands_in
from common import RESULTS_DIR, chat_outcome


def load_rows() -> list[dict]:
    rows = []
    for path in sorted(RESULTS_DIR.glob("c_repeatability_*.json")):
        for result in json.loads(path.read_text())["results"]:
            row = chat_outcome(result)
            row.update(prompt_id=result["prompt_id"], temperature=result["temperature"],
                       run=result["run"], latency_s=result["latency_s"])
            rows.append(row)
    return rows


def jaccard(a: list[str], b: list[str]) -> float:
    """Shared brands divided by all brands in either list; 1.0 if both are empty."""
    union = set(a) | set(b)
    return len(set(a) & set(b)) / len(union) if union else 1.0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--brands", action="store_true")
    args = parser.parse_args()

    rows = load_rows()
    lexicon = json.loads(BRANDS_FILE.read_text())
    print(f"{len(rows)} requests, {sum(not r['ok'] for r in rows)} failed, "
          f"${sum(r.get('cost_usd') or 0 for r in rows):.4f} total cost")

    groups = defaultdict(list)  # (temperature, prompt_id) -> rows
    for row in rows:
        if row["ok"]:
            row["brands"] = brands_in(row["text"], lexicon[row["prompt_id"]])
            groups[(row["temperature"], row["prompt_id"])].append(row)
    temperatures = sorted({t for t, _ in groups})
    prompt_ids = list(dict.fromkeys(r["prompt_id"] for r in rows))

    if args.brands:
        for p in prompt_ids:
            print(f"\n{p}: runs (of {len(groups[(temperatures[0], p)])}) that mention each brand, and that mention it first")
            names = list(dict.fromkeys(b for t in temperatures for r in groups[(t, p)] for b in r["brands"]))
            print(f"  {'brand':<28}" + "".join(f"  t={t:<4} first" for t in temperatures))
            table = []
            for name in names:
                cells = [(sum(name in r["brands"] for r in groups[(t, p)]),
                          sum(r["brands"][:1] == [name] for r in groups[(t, p)])) for t in temperatures]
                table.append((name, cells))
            for name, cells in sorted(table, key=lambda x: -sum(c[0] for c in x[1])):
                print(f"  {name:<28}" + "".join(f"  {n:>6} {f:>5}" for n, f in cells))
        return

    print("\nPer prompt and temperature. 'distinct' = different answer texts among the runs; "
          "'text sim' = mean pairwise similarity of the texts (1.0 = identical); "
          "'Jaccard' = mean pairwise overlap of brand sets; "
          "'top first' = share of runs whose first brand is the most common first brand.")
    header = (f"{'temp':<5} {'prompt':<8} {'n':>2} {'distinct':>8} {'text sim':>8} {'brands':>6} {'ever':>5} "
              f"{'Jaccard':>7} {'top first':>9} {'firsts':>6} {'tokens':>6} {'sd':>4} {'p50 s':>6}")
    print(header)
    summary = defaultdict(lambda: defaultdict(list))
    for t in temperatures:
        for p in prompt_ids:
            g = groups[(t, p)]
            if len(g) < 2:
                continue
            pairs = list(itertools.combinations(g, 2))
            text_sim = statistics.mean(difflib.SequenceMatcher(None, a["text"], b["text"]).ratio() for a, b in pairs)
            jac = statistics.mean(jaccard(a["brands"], b["brands"]) for a, b in pairs)
            firsts = Counter(r["brands"][0] if r["brands"] else "(none)" for r in g)
            top_first = firsts.most_common(1)[0][1] / len(g)
            tokens = [r["completion_tokens"] for r in g]
            ever = len({b for r in g for b in r["brands"]})
            stats = dict(distinct=len({r["text"] for r in g}), text_sim=text_sim,
                         brands=statistics.mean(len(r["brands"]) for r in g), ever=ever, jaccard=jac,
                         top_first=top_first, firsts=len(firsts), tokens=statistics.mean(tokens),
                         sd=statistics.stdev(tokens), p50=statistics.median(r["latency_s"] for r in g))
            for key, value in stats.items():
                summary[t][key].append(value)
            print(f"{t:<5} {p:<8} {len(g):>2} {stats['distinct']:>8} {text_sim:>8.2f} {stats['brands']:>6.1f} {ever:>5} "
                  f"{jac:>7.2f} {top_first:>9.0%} {len(firsts):>6} {stats['tokens']:>6.0f} {stats['sd']:>4.0f} {stats['p50']:>6.2f}")

    print("\nMean over prompts:")
    print(f"{'temp':<5} {'distinct':>8} {'text sim':>8} {'Jaccard':>7} {'top first':>9} {'tokens':>6} {'sd':>4} {'p50 s':>6}")
    for t in temperatures:
        s = {k: statistics.mean(v) for k, v in summary[t].items()}
        print(f"{t:<5} {s['distinct']:>8.1f} {s['text_sim']:>8.2f} {s['jaccard']:>7.2f} {s['top_first']:>9.0%} "
              f"{s['tokens']:>6.0f} {s['sd']:>4.0f} {s['p50']:>6.2f}")


if __name__ == "__main__":
    main()

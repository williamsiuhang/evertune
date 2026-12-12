"""Draws the charts in WRITEUP.md from the saved results.

    .venv/bin/python docs/writeup/make_charts.py

Reads the concurrency sweep (loadtest/discovery/results/h_*.json) and the load run
through the service (loadtest/results/batch_run_*.json). Brand counts come
from the load run's answer texts, which are not committed, so they are saved
to brand_mentions.json and read from there when the texts are missing.
Needs plotly and kaleido (and Chrome, which kaleido uses to draw the images).
"""
import json
from pathlib import Path

import plotly.graph_objects as go
from plotly.subplots import make_subplots

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
SWEEP = ROOT / "loadtest/discovery/results/h_concurrency_sweep_20261212T170917Z.json"
RUN = ROOT / "loadtest/results/batch_run_20261212T210626Z.json"
ANSWERS = ROOT / "loadtest/results/batch_answers_20261212T210626Z.jsonl"

BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"   # a colour-blind-safe order; text never uses them
INK, MUTED, GRID, AXIS, QUIET = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#dcdcdc"
FONT = "system-ui, -apple-system, 'Segoe UI', sans-serif"

# Hand-built brand lists for two of the 50 prompts; a brand counts if its name appears in the answer.
BRANDS = {
    "What is the best CRM for a small business with five salespeople?":
        ["HubSpot", "Pipedrive", "Zoho", "Freshsales", "Monday", "Salesforce"],
    "What is the best espresso machine for beginners under $500?":
        ["Gaggia", "Breville", "Roka", "Mr. Coffee", "Rancilio", "Flair"],
}
# The fault-injection run against the fake provider (docs/findings.md, issue #13): 1,000 requests each.
FAULT_RUNS = {
    "Retries off": {"Completed": 794, "Failed: 429": 134, "Failed: 500": 60, "Failed: timeout": 12},
    "Retries on": {"Completed": 991, "Failed: 429": 6, "Failed: 500": 3, "Failed: timeout": 0},
}


def style(fig, title, subtitle, width, height):
    fig.update_layout(
        title=dict(text=f"<b>{title}</b>", x=0, xref="paper", y=0.97, yanchor="top", font=dict(size=19, color=INK),
                   subtitle=dict(text=subtitle, font=dict(size=13, color=MUTED))),
        font=dict(family=FONT, size=13, color=INK), paper_bgcolor="white", plot_bgcolor="white",
        width=width, height=height, margin=dict(l=56, r=40, t=118, b=56), showlegend=False)
    fig.update_xaxes(showgrid=False, showline=True, linecolor=AXIS, ticks="", tickfont=dict(color=MUTED),
                     title_font=dict(color=MUTED, size=12), zeroline=False)
    fig.update_yaxes(showgrid=True, gridcolor=GRID, gridwidth=1, showline=False, ticks="", tickfont=dict(color=MUTED),
                     title_font=dict(color=MUTED, size=12), zeroline=False, rangemode="tozero", ticklabelstandoff=8)
    return fig


def panels(captions, spacing):
    """Side-by-side panels, each with a caption above its left edge."""
    fig = make_subplots(rows=1, cols=len(captions), horizontal_spacing=spacing, subplot_titles=captions)
    width = fig.layout.xaxis.domain[1] - fig.layout.xaxis.domain[0]
    for caption in fig.layout.annotations:
        caption.update(font=dict(size=13, color=MUTED), xanchor="left", x=caption.x - width / 2, yshift=14)
    return fig


def label(fig, text, x, y, col, **place):
    fig.add_annotation(text=text, x=x, y=y, showarrow=False, font=dict(size=12, color=MUTED), row=1, col=col, **place)


def reference(fig, text, col, x=None, y=None, level=1.0):
    """A dashed line across a panel, named at its end."""
    line = dict(color=MUTED, width=1.5, dash="6px,4px")
    if x is not None:
        fig.add_vline(x=x, line=line, row=1, col=col)
        label(fig, text, x, level, col, yref="y domain", xanchor="left", xshift=4, yanchor="top", align="left")
    else:
        fig.add_hline(y=y, line=line, row=1, col=col)
        label(fig, text, 1, y, col, xref="x domain", xanchor="right", yanchor="bottom")


def sweep():
    steps = json.loads(SWEEP.read_text())["summaries"]
    levels = [str(step["parallelism"]) for step in steps]
    fig = panels(["Time for one answer (seconds)", "Answers per second"], 0.12)
    for name, key, colour in (("slowest", "max_s", AQUA), ("p95", "p95_s", ORANGE), ("median", "p50_s", BLUE)):
        values = [step[key] for step in steps]
        fig.add_trace(go.Scatter(x=levels, y=values, mode="lines+markers", line=dict(color=colour, width=2),
                                 marker=dict(size=9, color=colour, line=dict(color="white", width=2))), row=1, col=1)
        label(fig, f"{name} {values[-1]:.2f}", len(levels) - 1, values[-1], 1, xanchor="left", xshift=10)
    rates = [step["answers_per_s_window"] for step in steps]
    fig.add_trace(go.Bar(x=levels, y=rates, width=0.2, marker=dict(color=BLUE, cornerradius=4),
                         text=[f"{rate:.1f}" for rate in rates], textposition="outside",
                         textfont=dict(color=INK, size=12), cliponaxis=False), row=1, col=2)
    fig.update_xaxes(type="category", title_text="Requests in flight")
    fig.update_yaxes(range=[0, 6.5], row=1, col=1)
    fig.update_yaxes(range=[0, 40], row=1, col=2)
    style(fig, "Latency stayed flat from 16 to 128 requests in flight; throughput doubled at each step",
          "Bare HTTP client to Claude Haiku 4.5 on OpenRouter, two minutes per level, 8,032 requests, no failures", 1200, 430)
    fig.update_layout(margin=dict(r=110))
    fig.write_image(OUT / "sweep.png", scale=2)


def load_run():
    run = json.loads(RUN.read_text())
    summary, start = run["summary"], run["series"]["in_flight"][0][0]
    batch = [call["latency_s"] for call in run["calls"] if call["client_type"] == "batch"]
    fig = panels(["Time for one answer (seconds), 5,000 calls", "Calls in flight during the run", "A chat request every 30 s (seconds)"], 0.07)
    fig.add_trace(go.Histogram(x=batch, xbins=dict(start=2.0, end=5.4, size=0.1), marker=dict(color=BLUE, line=dict(color="white", width=1))), row=1, col=1)
    for name in ("median", "p95", "p99"):
        key = {"median": "p50"}.get(name, name)
        reference(fig, f"{name}<br>{summary['latency_s'][key]:.2f}", 1, x=summary["latency_s"][key])
    fig.add_trace(go.Scatter(x=[at - start for at, _ in run["series"]["in_flight"]], y=[value for _, value in run["series"]["in_flight"]],
                             mode="lines", line=dict(color=BLUE, width=2)), row=1, col=2)
    reference(fig, "limit 64", 2, y=summary["parallelism"])
    fig.add_trace(go.Scatter(x=[ping["at"] - start for ping in run["chat_pings"]], y=[ping["seconds"] for ping in run["chat_pings"]],
                             mode="markers", marker=dict(size=10, color=BLUE, line=dict(color="white", width=2))), row=1, col=3)
    reference(fig, f"median batch call {summary['latency_s']['p50']:.2f}", 3, y=summary["latency_s"]["p50"])
    fig.update_xaxes(title_text="Seconds", row=1, col=1)
    fig.update_xaxes(title_text="Seconds since the batch started", row=1, col=2)
    fig.update_xaxes(title_text="Seconds since the batch started", row=1, col=3)
    fig.update_yaxes(title_text="Calls", range=[0, 720], row=1, col=1)
    fig.update_yaxes(range=[0, 72], row=1, col=2)
    fig.update_yaxes(range=[0, 5], row=1, col=3)
    style(fig, "Through the service: 5,000 of 5,000 answered, 56 in flight throughout, chat never waited",
          "50 prompts × 100 samples in one batch to Claude Haiku 4.5; 8 of the 64 slots are reserved for chat", 1300, 430)
    fig.write_image(OUT / "load_run.png", scale=2)


def retries():
    colours = {"Completed": QUIET, "Failed: 429": BLUE, "Failed: 500": ORANGE, "Failed: timeout": AQUA}
    rows = list(FAULT_RUNS)[::-1]
    fig = go.Figure()
    for outcome, colour in colours.items():
        fig.add_trace(go.Bar(y=rows, x=[FAULT_RUNS[row][outcome] for row in rows], name=outcome, orientation="h", width=0.3,
                             marker=dict(color=colour, line=dict(color="white", width=2))))
    for row in rows:
        failed = 1000 - FAULT_RUNS[row]["Completed"]
        fig.add_annotation(text=f"<b>{failed / 10:.1f}% failed</b>", x=1000, y=row, xanchor="left", xshift=10, showarrow=False, font=dict(size=13, color=INK))
    fig.update_layout(barmode="stack")
    style(fig, "Retries cut failed requests from 20.6% to 0.9%",
          "1,000 requests through the service to a fake provider that refuses 15% of calls (429), fails 5% (500) and hangs on 1%", 1200, 300)
    fig.update_layout(showlegend=True, legend=dict(orientation="h", x=0, y=1.02, yanchor="bottom", font=dict(color=MUTED), traceorder="normal"),
                      margin=dict(l=96, r=130, t=124))
    fig.update_xaxes(title_text="Requests", range=[0, 1000], showgrid=True, gridcolor=GRID, showline=False, tickformat=",")
    fig.update_yaxes(showgrid=False)
    fig.write_image(OUT / "retries.png", scale=2)


def brand_mentions():
    saved = OUT / "brand_mentions.json"
    if ANSWERS.exists():
        answers = [json.loads(line) for line in ANSWERS.read_text().splitlines()]
        counts = {prompt: {brand: sum(brand.lower() in (row.get("answer") or "").lower() for row in answers if row["prompt"] == prompt)
                           for brand in brands} for prompt, brands in BRANDS.items()}
        saved.write_text(json.dumps(counts, indent=2) + "\n")
    return json.loads(saved.read_text())


def mentions():
    counts = brand_mentions()
    fig = panels(["“Best CRM for a small business with five salespeople?”", "“Best espresso machine for beginners under $500?”"], 0.16)
    for col, brands in enumerate(counts.values(), start=1):
        ranked = sorted(brands.items(), key=lambda item: item[1])
        fig.add_trace(go.Bar(y=[brand for brand, _ in ranked], x=[count for _, count in ranked], orientation="h", width=0.45,
                             marker=dict(color=BLUE, cornerradius=4), text=[f"{count}%" for _, count in ranked],
                             textposition="outside", textfont=dict(color=INK, size=12), cliponaxis=False), row=1, col=col)
    style(fig, "100 samples turn one answer into a mention rate",
          "Share of 100 answers that name each brand, temperature 1.0, from the load run. Hand-built brand lists; about ±10 points at 50%", 1200, 400)
    fig.update_xaxes(range=[0, 112], showgrid=True, gridcolor=GRID, showline=False, tickvals=[0, 25, 50, 75, 100], ticktext=["0%", "25%", "50%", "75%", "100%"])
    fig.update_yaxes(showgrid=False, tickfont=dict(color=INK))
    fig.update_layout(margin=dict(l=96))
    fig.write_image(OUT / "mentions.png", scale=2)


if __name__ == "__main__":
    for chart in (sweep, load_run, retries, mentions):
        chart()
        print("drew", chart.__name__)

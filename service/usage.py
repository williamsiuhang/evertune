"""Usage records in Postgres (the "Cost and usage storage" box in the design).

One row per provider call, for billing and audit. Without DATABASE_URL
nothing is stored, so the service and its tests run without a database.
"""
import os

import asyncpg

# Dollars per million input and output tokens (OpenRouter's list price, 2026-12-12).
# The provider returns only token counts, so cost is computed here.
PRICES = {"anthropic/claude-haiku-4.5": (1.00, 5.00)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_records (
    id            BIGSERIAL PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    project       TEXT NOT NULL,
    client_type   TEXT NOT NULL,          -- 'chat' or 'batch'
    model         TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd      NUMERIC(12, 6) NOT NULL,
    latency_s     REAL NOT NULL,
    result        TEXT NOT NULL           -- 'ok', or the name of the error
);
CREATE INDEX IF NOT EXISTS usage_records_project ON usage_records (project, created_at);
"""

pool = None


async def connect():
    global pool
    if os.getenv("DATABASE_URL"):
        pool = await asyncpg.create_pool(os.environ["DATABASE_URL"])
        await pool.execute(SCHEMA)


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    input_price, output_price = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


async def save(project, client_type, model, input_tokens, output_tokens, cost, latency_s, result):
    if pool is not None:
        await pool.execute(
            "INSERT INTO usage_records (project, client_type, model, input_tokens, output_tokens, cost_usd, latency_s, result)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            project, client_type, model, input_tokens, output_tokens, cost, latency_s, result)


async def summary(project: str):
    """Totals for one project, split by client type. None if there is no database."""
    if pool is None:
        return None
    rows = await pool.fetch(
        "SELECT client_type, count(*) AS requests, count(*) FILTER (WHERE result <> 'ok') AS failed,"
        " sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens, sum(cost_usd) AS cost_usd"
        " FROM usage_records WHERE project = $1 GROUP BY client_type ORDER BY client_type", project)
    by_client = [{**dict(row), "cost_usd": float(row["cost_usd"])} for row in rows]
    totals = {key: sum(row[key] for row in by_client) for key in ("requests", "failed", "input_tokens", "output_tokens", "cost_usd")}
    return {"project": project, **totals, "by_client_type": by_client}

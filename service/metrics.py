"""Prometheus metrics for the LLM service (the "Observability" box in the design).

Scraped from GET /metrics. `prometheus_client` adds the process's own CPU
and memory figures (process_cpu_seconds_total, process_resident_memory_bytes).
"""
from prometheus_client import Counter, Gauge, Histogram

# Provider calls: is the vendor healthy, and what does it cost?
REQUESTS = Counter("llm_requests_total", "Provider calls by outcome", ["client_type", "result"])
RETRIES = Counter("llm_retries_total", "Failed provider calls that were tried again", ["client_type", "reason"])
LATENCY = Histogram("llm_request_seconds", "Time one provider call took", ["client_type"],
                    buckets=(0.5, 1, 2, 3, 4, 5, 7.5, 10, 15, 30))   # a default answer takes about 3.7 s
TOKENS = Counter("llm_tokens_total", "Tokens used", ["direction"])
COST = Counter("llm_cost_usd_total", "Cost in dollars, computed from token prices")

# Concurrency: are we at the limit, and who is waiting?
IN_FLIGHT = Gauge("llm_in_flight", "Provider calls in flight")
PARALLELISM = Gauge("llm_parallelism", "The provider's concurrency limit")
CHAT_RESERVED = Gauge("llm_chat_reserved", "Slots of the limit that only chat may use")
BATCH_PENDING = Gauge("llm_batch_pending", "Batch requests accepted but not finished")
QUEUE_WAIT = Histogram("llm_queue_wait_seconds", "Time a request waited for a free slot", ["client_type"],
                       buckets=(0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300))

# The API as a client sees it.
HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests", ["route", "status"])
HTTP_LATENCY = Histogram("http_request_seconds", "HTTP request time", ["route"])

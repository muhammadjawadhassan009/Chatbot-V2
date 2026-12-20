#!/usr/bin/env python3
"""
bench_search.py — measure /search latency (p50/p95/p99) and see WHICH STAGE
the time goes to (embed / vector / lexical / rerank), using the per-stage
`timings` the service returns.

Run it on the server, against the real data, with the real models:

  docker compose exec kb-service python scripts/bench_search.py \
      --tenant my-tenant --n 60 --concurrency 4

  # or with your own queries (one per line):
  ... --queries my_questions.txt

Reading the output:
  * client p50/p95 = what the backend actually waits for (includes HTTP).
  * server total   = time inside search(); the gap to client p50 is HTTP/JSON.
  * the stage means tell you what to tune: rerank high -> lower KB_RERANK_POOL
    or turn the reranker off; vector high -> Qdrant is remote/slow;
    embed high -> CPU starved (check `docker stats`).
Standard library only.
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

DEFAULT_QUERIES = [
    "what are the tuition fees", "how do I apply for a student visa", "what documents are required",
    "how long does processing take", "what about the deadline", "do you offer scholarships",
    "work permit requirements", "can I bring my family", "how much money do I need to show in my bank account",
    "what is the minimum IELTS score", "which cities are cheapest to live in", "do you help with accommodation",
]


def pct(values, p):
    if not values:
        return float("nan")
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(round(p / 100 * (len(s) - 1)))))]


def one(base_url, api_key, tenant, query, top_k):
    params = urllib.parse.urlencode({"tenantId": tenant, "query": query, "topK": top_k})
    req = urllib.request.Request(f"{base_url.rstrip('/')}/search?{params}")
    if api_key:
        req.add_header("x-api-key", api_key)
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.load(resp)
    return (time.perf_counter() - t0) * 1000, body


def summarize(samples):
    """samples: [(client_ms, body)] -> dict of stats (pure; unit-tested)."""
    client = [c for c, _ in samples]
    out = {
        "requests": len(samples),
        "client_ms": {"p50": round(pct(client, 50), 1), "p95": round(pct(client, 95), 1), "p99": round(pct(client, 99), 1), "max": round(max(client), 1) if client else None},
        "empty_results": sum(1 for _, b in samples if not b.get("results")),
    }
    stages = {}
    for _, b in samples:
        for k, v in (b.get("timings") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                stages.setdefault(k, []).append(v)
    out["server_stage_mean_ms"] = {k: round(statistics.fmean(v), 1) for k, v in stages.items()}
    if "totalMs" in stages:
        out["server_total_ms"] = {"p50": round(pct(stages["totalMs"], 50), 1), "p95": round(pct(stages["totalMs"], 95), 1)}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--api-key", default=os.environ.get("KB_SERVICE_API_KEY"), help="defaults to $KB_SERVICE_API_KEY (already set inside the container)")
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--queries", default=None, help="text file, one query per line")
    ap.add_argument("--n", type=int, default=60, help="total requests")
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--warmup", type=int, default=3, help="untimed requests first")
    a = ap.parse_args(argv)

    queries = [l.strip() for l in open(a.queries, encoding="utf-8") if l.strip()] if a.queries else DEFAULT_QUERIES
    work = [queries[i % len(queries)] for i in range(a.n)]
    for q in queries[: a.warmup]:
        one(a.base_url, a.api_key, a.tenant, q, a.top_k)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=a.concurrency) as pool:
        samples = list(pool.map(lambda q: one(a.base_url, a.api_key, a.tenant, q, a.top_k), work))
    wall = time.perf_counter() - t0

    report = summarize(samples)
    report["concurrency"] = a.concurrency
    report["throughput_rps"] = round(len(samples) / wall, 1)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

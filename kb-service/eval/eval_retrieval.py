#!/usr/bin/env python3
"""
eval_retrieval.py — measure retrieval quality against a hand-written question
set, and calibrate the relevance floors (KB_MIN_VECTOR_SCORE /
KB_MIN_RERANK_SCORE) from YOUR data instead of guessing.

Usage:
  python eval/eval_retrieval.py eval/questions.example.json \
      --base-url http://localhost:8000 --api-key "$KB_SERVICE_API_KEY" --top-k 5

Question file:
  {
    "tenantId": "my-tenant",
    "questions": [
      {"q": "How much are UK tuition fees?",
       "expect": {"sourceFile": "uk.md", "section": "Tuition fees"}},      # any subset of sourceFile/section/country, plus optional "contains"
      {"q": "Who won the 2022 World Cup?", "negative": true}              # a question the KB should NOT be able to answer
    ]
  }

Run it before and after a change (reranker on/off, new embedding model,
re-chunking) — 30-50 real questions is enough to see whether it helped.
Standard library only.
"""
import argparse
import json
import os
import statistics
import sys
import urllib.parse
import urllib.request


def matches(result: dict, expect: dict) -> bool:
    for key in ("sourceFile", "section", "country", "category"):
        if key in expect and result.get(key) != expect[key]:
            return False
    if "contains" in expect and expect["contains"].lower() not in (result.get("text") or "").lower():
        return False
    return True


def first_hit_rank(results: list, expect: dict):
    """1-based rank of the first matching result, or None."""
    for i, r in enumerate(results, start=1):
        if matches(r, expect):
            return i
    return None


def evaluate(per_question: list, top_k: int) -> dict:
    """per_question: [{"q":..., "expect":{...} | None, "negative": bool, "results":[...]}]"""
    positives = [p for p in per_question if not p.get("negative")]
    ranks = [first_hit_rank(p["results"], p["expect"]) for p in positives]
    n = len(positives) or 1

    def hit_at(k):
        return sum(1 for r in ranks if r is not None and r <= k) / n

    mrr = sum(1.0 / r for r in ranks if r) / n
    return {
        "positives": len(positives),
        "negatives": len(per_question) - len(positives),
        "hit@1": round(hit_at(1), 3),
        "hit@3": round(hit_at(3), 3),
        f"hit@{top_k}": round(hit_at(top_k), 3),
        "mrr": round(mrr, 3),
        "misses": [p["q"] for p, r in zip(positives, ranks) if r is None],
    }


def _top(results: list, field: str):
    vals = [r[field] for r in results if field in r]
    return max(vals) if vals else None


def suggest_floor(per_question: list, field: str = "vectorScore") -> dict:
    """Pick a relevance floor that separates 'questions the KB can answer' from
    'questions it can't'. Uses the best-scoring result of each question:
      * positive questions where the right chunk was found: their top score
      * negative questions: their top score (anything returned for these is
        noise the LLM should not be shown)
    A safe floor sits above every negative and below (nearly) every positive."""
    pos = [_top(p["results"], field) for p in per_question
           if not p.get("negative") and first_hit_rank(p["results"], p["expect"]) is not None]
    neg = [_top(p["results"], field) for p in per_question if p.get("negative")]
    pos = [v for v in pos if v is not None]
    neg = [v for v in neg if v is not None]
    if not pos or not neg:
        return {"field": field, "suggestion": None, "reason": "need at least one answerable and one unanswerable (\"negative\": true) question that returned scores"}
    pos_low = min(pos)
    pos_p10 = sorted(pos)[max(int(len(pos) * 0.1) - 1, 0)]
    neg_high = max(neg)
    if neg_high < pos_low:
        floor = round((neg_high + pos_low) / 2, 3)
        return {"field": field, "suggestion": floor, "clean_separation": True, "negatives_max": round(neg_high, 3), "positives_min": round(pos_low, 3)}
    if neg_high < pos_p10:
        floor = round((neg_high + pos_p10) / 2, 3)
        return {"field": field, "suggestion": floor, "clean_separation": False,
                "reason": "separates all negatives from ~90% of answerable questions; the lowest-scoring answerable ones would be dropped",
                "negatives_max": round(neg_high, 3), "positives_p10": round(pos_p10, 3)}
    return {"field": field, "suggestion": None, "clean_separation": False,
            "reason": "scores of answerable and unanswerable questions overlap — a floor on this score would hurt more than help. A cross-encoder reranker (KB_RERANK_MODEL) separates them far better.",
            "negatives_max": round(neg_high, 3), "positives_min": round(pos_low, 3)}


def fetch(base_url: str, api_key: str, tenant: str, q: str, top_k: int, country=None, category=None) -> list:
    params = {"tenantId": tenant, "query": q, "topK": str(top_k)}
    if country:
        params["country"] = country
    if category:
        params["category"] = category
    req = urllib.request.Request(f"{base_url.rstrip('/')}/search?{urllib.parse.urlencode(params)}")
    if api_key:
        req.add_header("x-api-key", api_key)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp).get("results", [])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("questions_file")
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--api-key", default=os.environ.get("KB_SERVICE_API_KEY"), help="defaults to $KB_SERVICE_API_KEY (already set inside the container)")
    ap.add_argument("--top-k", type=int, default=5)
    args = ap.parse_args(argv)

    spec = json.load(open(args.questions_file, encoding="utf-8"))
    tenant = spec["tenantId"]
    per_question = []
    for item in spec["questions"]:
        results = fetch(args.base_url, args.api_key, tenant, item["q"], args.top_k, item.get("country"), item.get("category"))
        per_question.append({"q": item["q"], "expect": item.get("expect"), "negative": bool(item.get("negative")), "results": results})

    report = evaluate(per_question, args.top_k)
    print(json.dumps(report, indent=2))
    print("\nRelevance-floor calibration (use for KB_MIN_VECTOR_SCORE / KB_MIN_RERANK_SCORE):")
    print(json.dumps(suggest_floor(per_question, "vectorScore"), indent=2))
    if any("rerankScore" in r for p in per_question for r in p["results"]):
        print(json.dumps(suggest_floor(per_question, "rerankScore"), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

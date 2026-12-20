import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
import eval_retrieval as ev


def R(source, section, vs, rs=None):
    d = {"sourceFile": source, "section": section, "text": f"{section} text", "vectorScore": vs}
    if rs is not None:
        d["rerankScore"] = rs
    return d


def test_matches_and_rank():
    results = [R("a.md", "X", 0.5), R("a.md", "Fees", 0.4), R("b.md", "Fees", 0.3)]
    assert ev.first_hit_rank(results, {"section": "Fees"}) == 2
    assert ev.first_hit_rank(results, {"sourceFile": "b.md", "section": "Fees"}) == 3
    assert ev.first_hit_rank(results, {"section": "Nope"}) is None
    assert ev.matches({"text": "Study Permit rules"}, {"contains": "study permit"})


def test_evaluate_metrics():
    qs = [
        {"q": "q1", "expect": {"section": "Fees"}, "results": [R("a", "Fees", .6)]},                          # rank 1
        {"q": "q2", "expect": {"section": "Visa"}, "results": [R("a", "X", .5), R("a", "Visa", .4)]},        # rank 2
        {"q": "q3", "expect": {"section": "Gone"}, "results": [R("a", "X", .5)]},                           # miss
        {"q": "neg", "negative": True, "results": [R("a", "X", .2)]},
    ]
    rep = ev.evaluate(qs, 5)
    assert rep["positives"] == 3 and rep["negatives"] == 1
    assert rep["hit@1"] == round(1 / 3, 3) and rep["hit@3"] == round(2 / 3, 3)
    assert rep["mrr"] == round((1 + 0.5) / 3, 3)
    assert rep["misses"] == ["q3"]


def test_suggest_floor_clean_separation():
    qs = [
        {"q": "p1", "expect": {"section": "A"}, "results": [R("f", "A", 0.70)]},
        {"q": "p2", "expect": {"section": "B"}, "results": [R("f", "B", 0.60)]},
        {"q": "n1", "negative": True, "results": [R("f", "Z", 0.30)]},
        {"q": "n2", "negative": True, "results": [R("f", "Z", 0.35)]},
    ]
    out = ev.suggest_floor(qs)
    assert out["clean_separation"] is True and out["suggestion"] == round((0.35 + 0.60) / 2, 3)


def test_suggest_floor_overlap_recommends_nothing():
    qs = [
        {"q": "p1", "expect": {"section": "A"}, "results": [R("f", "A", 0.40)]},
        {"q": "n1", "negative": True, "results": [R("f", "Z", 0.55)]},
    ]
    out = ev.suggest_floor(qs)
    assert out["suggestion"] is None and "reranker" in out["reason"]


def test_suggest_floor_needs_both_kinds():
    assert ev.suggest_floor([{"q": "p", "expect": {"section": "A"}, "results": [R("f", "A", .5)]}])["suggestion"] is None


def test_bench_summarize():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import bench_search as bs
    samples = [(10.0 + i, {"results": [1], "timings": {"embedMs": 2.0, "vectorMs": 3.0, "totalMs": 5.0 + i, "reranked": False}}) for i in range(10)]
    samples.append((99.0, {"results": [], "timings": {"embedMs": 4.0, "totalMs": 50.0}}))
    r = bs.summarize(samples)
    assert r["requests"] == 11 and r["empty_results"] == 1
    assert r["client_ms"]["max"] == 99.0 and r["client_ms"]["p50"] <= r["client_ms"]["p95"]
    assert r["server_stage_mean_ms"]["embedMs"] == round((2.0 * 10 + 4.0) / 11, 1)
    assert "reranked" not in r["server_stage_mean_ms"]  # booleans are not durations
    assert bs.pct([], 50) != bs.pct([], 50)  # nan on empty

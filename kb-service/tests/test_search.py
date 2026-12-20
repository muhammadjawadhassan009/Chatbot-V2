import config
import rerank
from conftest import SEEN_TEXTS


def _ingest(ing, tenant, path, **kw):
    r = ing.ingest_file(tenant, path, path.name, **kw)
    assert r["status"] == "ingested", r
    return r


def test_search_finds_right_section(ing, write_doc):
    from conftest import UK_DOC
    _ingest(ing, "t_basic", write_doc("uk.md", UK_DOC), country="United Kingdom")
    res = ing.search("t_basic", "how much are tuition fees", top_k=3)
    assert res, "expected results"
    assert res[0]["section"] == "Tuition fees"
    assert "vectorScore" in res[0] and res[0]["vectorScore"] > 0
    assert "rerankScore" not in res[0]  # reranker is off by default


def test_tenant_isolation(ing, write_doc):
    from conftest import UK_DOC, CA_DOC
    _ingest(ing, "t_iso_a", write_doc("a.md", UK_DOC))
    _ingest(ing, "t_iso_b", write_doc("b.md", CA_DOC))
    a = ing.search("t_iso_a", "tuition fees", top_k=10)
    b = ing.search("t_iso_b", "tuition fees", top_k=10)
    assert a and b
    assert all(r["sourceFile"] == "a.md" for r in a)
    assert all(r["sourceFile"] == "b.md" for r in b)
    assert ing.search("t_nobody", "tuition fees") == []


def test_country_filter(ing, write_doc):
    from conftest import UK_DOC, CA_DOC
    _ingest(ing, "t_country", write_doc("uk2.md", UK_DOC), country="United Kingdom")
    _ingest(ing, "t_country", write_doc("ca2.md", CA_DOC), country="Canada")
    res = ing.search("t_country", "tuition fees", top_k=10, country="Canada")
    assert res and all(r["country"] == "Canada" for r in res)


def test_tenant_id_not_embedded_but_context_is(ing, write_doc):
    from conftest import UK_DOC
    SEEN_TEXTS.clear()
    _ingest(ing, "t_meta_unique_tenant_xyz", write_doc("ctx.md", UK_DOC), country="United Kingdom")
    joined = "\n".join(SEEN_TEXTS)
    assert "t_meta_unique_tenant_xyz" not in joined, "tenantId must not pollute embedded text"
    assert "section: Tuition fees" in joined, "section heading should be part of the embedded text"
    assert "country: United Kingdom" in joined


def test_excluded_keys_do_not_change_dedup_hash():
    from llama_index.core import Document
    md = {"tenantId": "t", "sourceFile": "f", "section": "s"}
    a = Document(text="hello", doc_id="d", metadata=md)
    b = Document(text="hello", doc_id="d", metadata=md, excluded_embed_metadata_keys=["tenantId"], excluded_llm_metadata_keys=["tenantId"])
    assert a.hash == b.hash, "excluding keys must not force every existing file to re-ingest"


def test_reupload_is_still_deduplicated(ing, write_doc):
    from conftest import UK_DOC
    p = write_doc("dedup.md", UK_DOC)
    assert ing.ingest_file("t_dedup", p, "dedup.md")["status"] == "ingested"
    assert ing.ingest_file("t_dedup", p, "dedup.md")["status"] == "unchanged"


def test_tokenizer():
    t = ing_tokenize = __import__("ingestion")._tokenize
    assert t("Universities in the UK") == t("university UK")  # stemming + stopwords
    assert "uk" in t("the UK") and "us" in t("studying in the US")
    assert t("what is the") == []


def test_all_stopword_chunk_does_not_crash_bm25(ing, write_doc):
    doc = "## A\n---\n\n## B\n***\n"
    p = write_doc("sym.md", doc)
    ing.ingest_file("t_sym", p, "sym.md")
    ing.search("t_sym", "what is the", top_k=3)  # all-empty BM25 corpus + empty query tokens


def test_number_variants_threaded_path_matches_sequential(ing, write_doc, monkeypatch):
    from conftest import UK_DOC
    _ingest(ing, "t_thr", write_doc("thr.md", UK_DOC))
    seq = ing.search("t_thr", "fees of twenty thousand pounds", top_k=4)
    real_store = ing.get_vector_store()
    monkeypatch.setattr(ing, "get_vector_store", lambda *a, **k: real_store)
    thr = ing.search("t_thr", "fees of twenty thousand pounds", top_k=4, qdrant_url="http://threaded-path.invalid")
    assert [r["text"] for r in seq] == [r["text"] for r in thr]


# ---- reranker plumbing (fake model; the real one needs a download) -------

def test_reranker_reorders_and_reports_scores(ing, write_doc, monkeypatch):
    from conftest import UK_DOC
    _ingest(ing, "t_rr", write_doc("rr.md", UK_DOC))
    base = ing.search("t_rr", "tuition fees", top_k=3)
    monkeypatch.setattr(rerank, "is_ready", lambda: True)
    # Pretend the cross-encoder thinks the LAST hybrid result is best.
    monkeypatch.setattr(rerank, "rerank", lambda q, passages: [float(i) for i in range(len(passages))])
    out = ing.search("t_rr", "tuition fees", top_k=3)
    assert out[0]["text"] != base[0]["text"]
    assert all("rerankScore" in r for r in out)
    assert [r["rerankScore"] for r in out] == sorted([r["rerankScore"] for r in out], reverse=True)


def test_reranker_failure_keeps_hybrid_order(ing, write_doc, monkeypatch):
    from conftest import UK_DOC
    _ingest(ing, "t_rr2", write_doc("rr2.md", UK_DOC))
    base = ing.search("t_rr2", "tuition fees", top_k=3)
    monkeypatch.setattr(rerank, "rerank", lambda q, p: None)  # off / not ready / errored
    assert [r["text"] for r in ing.search("t_rr2", "tuition fees", top_k=3)] == [r["text"] for r in base]


def test_rerank_module_fails_open_without_fastembed_reranker(monkeypatch):
    monkeypatch.setattr(config, "RERANK_MODEL", "some/model")
    monkeypatch.setattr(rerank, "_state", "idle")
    rerank.warmup()  # pinned fastembed 0.3.6 has no fastembed.rerank -> must not raise
    assert rerank.status()["state"] == "failed"
    assert rerank.rerank("q", ["p"]) is None


# ---- relevance floors -----------------------------------------------------

def test_min_vector_score_drops_irrelevant(ing, write_doc, monkeypatch):
    from conftest import UK_DOC
    _ingest(ing, "t_floor", write_doc("floor.md", UK_DOC))
    assert ing.search("t_floor", "quantum chromodynamics lagrangian", top_k=5)  # default: always returns top-k
    monkeypatch.setattr(config, "MIN_VECTOR_SCORE", 0.3)
    assert ing.search("t_floor", "quantum chromodynamics lagrangian", top_k=5) == []
    assert ing.search("t_floor", "tuition fees", top_k=5)  # relevant query still passes


def test_min_rerank_score(ing, write_doc, monkeypatch):
    from conftest import UK_DOC
    _ingest(ing, "t_floor2", write_doc("floor2.md", UK_DOC))
    monkeypatch.setattr(rerank, "is_ready", lambda: True)
    monkeypatch.setattr(rerank, "rerank", lambda q, passages: [5.0] + [-9.0] * (len(passages) - 1))
    monkeypatch.setattr(config, "MIN_RERANK_SCORE", 0.0)
    assert len(ing.search("t_floor2", "tuition fees", top_k=5)) == 1


def test_no_cross_tenant_leak_even_if_vector_store_ignores_filters(ing, write_doc, monkeypatch):
    """Defense in depth: simulate the vector store dropping the filter (what
    llama-index-vector-stores-qdrant does when query_str is empty)."""
    from conftest import UK_DOC, CA_DOC
    _ingest(ing, "t_leak_a", write_doc("leak_a.md", UK_DOC))
    _ingest(ing, "t_leak_b", write_doc("leak_b.md", CA_DOC))
    monkeypatch.setattr(ing, "_tenant_filter", lambda *a, **k: None)  # no filter reaches the store at all
    res = ing.search("t_leak_a", "tuition fees", top_k=10)
    assert res and all(r["sourceFile"] == "leak_a.md" for r in res)
    assert ing.search("t_nobody_at_all", "tuition fees", top_k=10) == []


def test_direct_store_query_always_sends_query_str(ing, write_doc, monkeypatch):
    """Guards the library quirk itself: a query without query_str is unfiltered."""
    from conftest import UK_DOC
    _ingest(ing, "t_qs", write_doc("qs.md", UK_DOC))
    seen = []
    cls = type(ing.get_vector_store())
    real = cls.query
    monkeypatch.setattr(cls, "query", lambda self, q, **k: (seen.append(q), real(self, q, **k))[1])
    ing.search("t_qs", "tuition fees")
    assert seen and all(q.query_str for q in seen)


def test_get_embed_model_is_loaded_once_under_concurrency(monkeypatch):
    import threading, time
    import ingestion
    monkeypatch.setattr(ingestion, "_embed_model", None)
    loads = []

    class Slow:
        def __init__(self, **kw):
            loads.append(1)
            time.sleep(0.15)

    monkeypatch.setattr(ingestion, "FastEmbedEmbedding", Slow)
    got = []
    threads = [threading.Thread(target=lambda: got.append(ingestion.get_embed_model())) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(loads) == 1, f"model loaded {len(loads)} times"
    assert all(m is got[0] for m in got)


def test_warmup_never_raises_and_reports_state(monkeypatch):
    import ingestion
    monkeypatch.setattr(ingestion, "_warm", {"state": "idle", "seconds": None, "error": None})
    monkeypatch.setattr(ingestion, "get_embed_model", lambda: (_ for _ in ()).throw(RuntimeError("no network")))
    ingestion.warmup()
    st = ingestion.warm_status()
    assert st["state"] == "failed" and "no network" in st["error"]


def test_search_reports_stage_timings(ing, write_doc):
    from conftest import UK_DOC
    _ingest(ing, "t_timing", write_doc("timing.md", UK_DOC))
    t = {}
    out = ing.search("t_timing", "tuition fees", top_k=3, timings=t)
    assert out
    for k in ("embedMs", "vectorMs", "lexicalMs", "rerankMs", "totalMs"):
        assert k in t and t[k] >= 0, k
    assert t["totalMs"] >= t["embedMs"]
    assert t["reranked"] is False
    empty = {}
    assert ing.search("t_nobody_timing", "tuition", timings=empty) == [] and "totalMs" in empty

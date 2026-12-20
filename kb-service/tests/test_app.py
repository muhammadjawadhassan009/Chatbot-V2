import json

from fastapi.testclient import TestClient

import app as app_module
import ingestion


def test_health_reports_warm_state():
    client = TestClient(app_module.app)
    body = client.get("/health").json()
    assert body["status"] == "ok" and "warm" in body and "reranker" in body["warm"]


def test_reindex_passes_arguments_to_the_right_parameters(monkeypatch):
    """Regression: args after `category` used to be shifted one slot, putting
    the Qdrant URL into `date`, the API key into `qdrant_url`, and the
    collection name into `qdrant_api_key`."""
    tenant, fname = "t_reidx", "doc.md"
    stored = ingestion._persisted_file_path(tenant, fname, "Canada", None)
    stored.write_text("## A\nx\n\n## B\ny\n")
    ingestion._save_registry(tenant, {ingestion._registry_key(fname, "Canada", None): {"filename": fname, "date": "2024-05-01"}})

    captured = {}
    monkeypatch.setattr(app_module, "_run_ingest_job", lambda *a, **k: captured.update(args=a, kwargs=k))
    client = TestClient(app_module.app)
    r = client.post(f"/tenants/{tenant}/files/{fname}/reindex", params={"country": "Canada", "qdrantUrl": "https://q.example", "qdrantApiKey": "KEY", "collectionName": "COLL"})
    assert r.status_code == 200
    k = captured["kwargs"]
    assert k["date"] == "2024-05-01"
    assert k["qdrant_url"] == "https://q.example"
    assert k["qdrant_api_key"] == "KEY"
    assert k["collection_name"] == "COLL"
    assert k["country"] == "Canada"


def test_ready_endpoint_reflects_warmup(monkeypatch):
    import config
    client = TestClient(app_module.app)
    monkeypatch.setattr(config, "WARMUP_ON_STARTUP", True)
    monkeypatch.setattr(ingestion, "_warm", {"state": "warming", "seconds": None, "error": None})
    assert client.get("/ready").status_code == 503
    monkeypatch.setattr(ingestion, "_warm", {"state": "ready", "seconds": 1.0, "error": None})
    assert client.get("/ready").status_code == 200
    # a failed warm-up must not wedge the container forever: requests load models lazily
    monkeypatch.setattr(ingestion, "_warm", {"state": "failed", "seconds": 1.0, "error": "x"})
    assert client.get("/ready").status_code == 200
    # warm-up disabled => always ready
    monkeypatch.setattr(config, "WARMUP_ON_STARTUP", False)
    monkeypatch.setattr(ingestion, "_warm", {"state": "idle", "seconds": None, "error": None})
    assert client.get("/ready").status_code == 200


def test_search_endpoint_includes_timings(ing, write_doc):
    from conftest import UK_DOC
    p = write_doc("api_t.md", UK_DOC)
    ing.ingest_file("t_api_timing", p, "api_t.md")
    r = TestClient(app_module.app).get("/search", params={"tenantId": "t_api_timing", "query": "tuition fees"})
    body = r.json()
    assert r.status_code == 200 and body["results"] and body["timings"]["totalMs"] >= 0

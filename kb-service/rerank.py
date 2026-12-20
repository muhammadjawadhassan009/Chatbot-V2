"""
rerank.py — optional cross-encoder reranking for search().

Why: hybrid retrieval (vector + BM25 + RRF) decides which chunks are
*probably* relevant by scoring the query and each chunk separately. A
cross-encoder reads the query and a chunk TOGETHER and scores how well that
chunk actually answers that question — it is consistently the single biggest
retrieval-quality upgrade available after hybrid search, at the cost of
~50-300ms of CPU for ~20 chunks with a small model.

Design rules (this service has a tight latency budget, see kbClient.js):
  * OFF by default (config.RERANK_MODEL empty) — turning it on is a
    deliberate decision, not a side effect of deploying this file.
  * Never blocks a request waiting for a model download/load. The model is
    loaded by warmup() in a background thread at boot; until it is ready,
    rerank() returns None and the caller keeps the hybrid ordering.
  * Fails OPEN. Any import/load/inference error is logged once and the
    reranker disables itself — search keeps working exactly as before.
"""
import threading

import config

_lock = threading.Lock()
_model = None
_state = "off" if not config.RERANK_MODEL else "idle"  # off | idle | loading | ready | failed
_error = None


def status() -> dict:
    return {"enabled": bool(config.RERANK_MODEL), "state": _state, "model": config.RERANK_MODEL or None, "error": _error}


def is_ready() -> bool:
    return _state == "ready" and _model is not None


def warmup() -> None:
    """Load the model. Safe to call from a background thread, and idempotent."""
    global _model, _state, _error
    if not config.RERANK_MODEL:
        return
    with _lock:
        if _state in ("ready", "loading", "failed"):
            return
        _state = "loading"
    try:
        # Imported lazily: fastembed < 0.4.2 has no reranker module, and a
        # missing import must disable this feature, not crash the service.
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        model = TextCrossEncoder(model_name=config.RERANK_MODEL, cache_dir=str(config.FASTEMBED_CACHE_DIR))
        # One tiny inference so the first real request doesn't pay ONNX
        # session warm-up cost.
        list(model.rerank("warmup", ["warmup"]))
        _model = model
        _state = "ready"
        print(f"Reranker ready: {config.RERANK_MODEL}")
    except Exception as e:  # noqa: BLE001 — fail open by design
        _state = "failed"
        _error = f"{type(e).__name__}: {e}"
        print(f"⚠️  Reranker disabled ({_error}). Search continues with hybrid ordering only.")


def rerank(query: str, passages: list):
    """Returns a list of float scores aligned with `passages`, or None when
    the reranker is off / not ready / errors (caller must then keep its own
    ordering)."""
    global _state, _error
    if not is_ready() or not passages:
        return None
    try:
        return [float(s) for s in _model.rerank(query, passages)]
    except Exception as e:  # noqa: BLE001
        _state = "failed"
        _error = f"{type(e).__name__}: {e}"
        print(f"⚠️  Reranker errored at inference and was disabled ({_error}).")
        return None

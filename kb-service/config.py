import os
from pathlib import Path

BASE_DIR = Path(__file__).parent
STORAGE_DIR = Path(os.getenv("KB_STORAGE_DIR", BASE_DIR / "storage"))
QDRANT_LOCAL_PATH = STORAGE_DIR / "qdrant"
DOCSTORE_DIR = STORAGE_DIR / "docstore"
FILES_DIR = STORAGE_DIR / "files"  # persisted original uploads — enables reindex without re-upload
UPLOAD_TMP_DIR = Path(os.getenv("KB_UPLOAD_TMP_DIR", BASE_DIR / "tmp_uploads"))

# Qdrant connection: if QDRANT_URL is set, connect to a real (self-hosted or
# Qdrant Cloud) instance — this is the Phase 1 production path. If unset,
# fall back to Qdrant's embedded local mode (on-disk, no server process) —
# zero infra needed for local dev, same client API either way, so ingestion
# code never has to know which mode it's in.
QDRANT_URL = os.getenv("QDRANT_URL") or None
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY") or None
# Single shared collection, multi-tenant via a tenantId payload filter —
# NOT one collection per tenant. See ingestion.py's module docstring for
# the full reasoning (tenant-optimized HNSW config, mandatory search filter).
QDRANT_COLLECTION_NAME = os.getenv("QDRANT_COLLECTION_NAME", "kb_shared")

# fastembed: local, free, ONNX-based (no PyTorch). This model produces
# 384-dimensional vectors — if you change it, existing collections will
# have the wrong vector size and need re-ingesting from scratch.
EMBED_MODEL = os.getenv("KB_EMBED_MODEL", "BAAI/bge-small-en-v1.5")


def _resolve_embed_dim(model_name: str) -> int:
    """Vector size for the collection. Was a hardcoded 384, which silently
    breaks the moment someone switches KB_EMBED_MODEL to anything that isn't
    384-dimensional (e.g. a multilingual or larger model) — the collection
    would be created with the wrong size and every upsert would fail.
    Resolution order: explicit KB_EMBED_DIM override, then fastembed's own
    catalogue of supported models, then the old default."""
    explicit = os.getenv("KB_EMBED_DIM")
    if explicit:
        return int(explicit)
    try:
        from fastembed import TextEmbedding
        for m in TextEmbedding.list_supported_models():
            if m.get("model") == model_name and m.get("dim"):
                return int(m["dim"])
    except Exception:
        pass
    return 384


EMBED_DIM = _resolve_embed_dim(EMBED_MODEL)

# --- Retrieval quality knobs (all default to "behave exactly as before") ---
#
# Optional cross-encoder reranker. Empty = off. Needs fastembed >= 0.4.2 (the
# pinned 0.3.6 has no reranker); see CHANGES.md before enabling. A good small
# choice is "Xenova/ms-marco-MiniLM-L-6-v2". Fails OPEN: if the model can't be
# loaded, search silently keeps the hybrid (vector + BM25) ordering.
RERANK_MODEL = os.getenv("KB_RERANK_MODEL", "").strip()
RERANK_POOL = int(os.getenv("KB_RERANK_POOL", "20"))  # how many fused candidates the reranker re-scores

# Relevance floors. A chunk below the floor is dropped instead of being
# injected into the LLM prompt as "source material". 0 = disabled. The right
# values depend on your data — measure them with eval/eval_retrieval.py
# rather than guessing. MIN_VECTOR_SCORE is cosine similarity (0..1);
# MIN_RERANK_SCORE is the cross-encoder's raw score and only applies when the
# reranker is on.
MIN_VECTOR_SCORE = float(os.getenv("KB_MIN_VECTOR_SCORE", "0"))
MIN_RERANK_SCORE = os.getenv("KB_MIN_RERANK_SCORE")
MIN_RERANK_SCORE = float(MIN_RERANK_SCORE) if MIN_RERANK_SCORE not in (None, "") else None

# Warm the embedding model (and reranker) in a background thread at boot so
# the first real request after a cold start doesn't pay the model-load cost.
WARMUP_ON_STARTUP = os.getenv("KB_WARMUP_ON_STARTUP", "1") != "0"

CHUNK_SIZE = int(os.getenv("KB_CHUNK_SIZE", "512"))       # tokens
CHUNK_OVERLAP = int(os.getenv("KB_CHUNK_OVERLAP", "64"))  # tokens

MAX_FILE_SIZE_MB = int(os.getenv("KB_MAX_FILE_SIZE_MB", "25"))
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md", ".csv", ".html", ".htm", ".json"}

# Shared-secret auth between the Node backend and this service. Required —
# this service has no per-tenant auth of its own, so it must never be
# reachable by anything other than your trusted backend.
KB_SERVICE_API_KEY = os.getenv("KB_SERVICE_API_KEY") or None

# In Docker the models are baked into the image at build time (see Dockerfile)
# and FASTEMBED_CACHE_DIR points at that read-only-ish location, so a cold
# start only loads files from local disk and never downloads anything.
FASTEMBED_CACHE_DIR = Path(os.getenv("FASTEMBED_CACHE_DIR", STORAGE_DIR / "fastembed_cache"))

for d in (STORAGE_DIR, QDRANT_LOCAL_PATH, DOCSTORE_DIR, FILES_DIR, UPLOAD_TMP_DIR, FASTEMBED_CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)

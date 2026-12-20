# KB service image. Models are downloaded at BUILD time and baked in, so a
# container start only reads them from local disk: no download, no
# first-request stall, works even if HuggingFace is unreachable at runtime.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# These must match the runtime values (docker-compose passes the same .env
# values as build args AND environment). Empty KB_RERANK_MODEL = no reranker.
ARG KB_EMBED_MODEL=BAAI/bge-small-en-v1.5
ARG KB_RERANK_MODEL=Xenova/ms-marco-MiniLM-L-6-v2
ENV KB_EMBED_MODEL=${KB_EMBED_MODEL} \
    KB_RERANK_MODEL=${KB_RERANK_MODEL} \
    FASTEMBED_CACHE_DIR=/models \
    KB_STORAGE_DIR=/data

RUN python - <<'PY'
import os
from fastembed import TextEmbedding
cache = os.environ["FASTEMBED_CACHE_DIR"]
print("Prefetching embedding model:", os.environ["KB_EMBED_MODEL"])
TextEmbedding(os.environ["KB_EMBED_MODEL"], cache_dir=cache)
rr = os.environ.get("KB_RERANK_MODEL", "").strip()
if rr:
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    print("Prefetching reranker:", rr)
    TextCrossEncoder(rr, cache_dir=cache)
PY

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data /models \
    && chown -R app:app /data /models /app
COPY --chown=app:app . .
USER app

EXPOSE 8000
# One worker on purpose: each worker would load its own copy of the models
# (RAM x N) and ONNX already uses multiple cores inside a single process.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-keep-alive", "30"]

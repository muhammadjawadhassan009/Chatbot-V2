"""
Test harness for kb-service. Runs the REAL ingestion + search code paths
(LlamaIndex pipeline, embedded Qdrant, BM25, RRF) with a deterministic
hash-based embedder standing in for the ONNX model, so tests need no network
or model download.
"""
import hashlib
import math
import os
import re
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="kb_tests_")
os.environ["KB_STORAGE_DIR"] = _TMP
os.environ["KB_WARMUP_ON_STARTUP"] = "0"
os.environ.pop("QDRANT_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from llama_index.core.embeddings import BaseEmbedding

DIM = 384
SEEN_TEXTS: list = []  # every text the (fake) embedder was asked to embed


def _vec(text: str):
    v = [0.0] * DIM
    for tok in re.findall(r"[a-z0-9]+", text.lower()):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        v[h % DIM] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class FakeEmbedding(BaseEmbedding):
    """Bag-of-hashed-words embedder: similar wording => higher cosine."""
    @classmethod
    def class_name(cls):
        return "FakeEmbedding"

    def _get_query_embedding(self, query):
        return _vec(query)

    async def _aget_query_embedding(self, query):
        return _vec(query)

    def _get_text_embedding(self, text):
        SEEN_TEXTS.append(text)
        return _vec(text)


@pytest.fixture(scope="session")
def ing():
    import ingestion
    ingestion._embed_model = FakeEmbedding(model_name="fake")
    ingestion._embed_query_cached.cache_clear()
    return ingestion


@pytest.fixture()
def write_doc(tmp_path):
    def _write(name: str, text: str) -> Path:
        p = tmp_path / name
        p.write_text(text, encoding="utf-8")
        return p
    return _write


UK_DOC = """# UK Study Guide

Overview of studying in the UK.

## Tuition fees
Undergraduate tuition fees in the United Kingdom are about 20,000 pounds per year for international students.

## Student visa
The UK student visa requires a confirmation of acceptance for studies and proof of funds.

## Accommodation
University halls of residence cost about 150 pounds per week in most cities.
"""

CA_DOC = """# Canada Study Guide

## Tuition fees
Undergraduate tuition fees in Canada average 25,000 dollars per year for international students.

## Study permit
A Canadian study permit requires a letter of acceptance from a designated learning institution.
"""

"""
ingestion.py — the actual knowledge-base mechanics. Everything here is an
internal implementation detail of this service; app.py is the only public
surface (POST /ingest, GET /search, etc.). The Node chat backend should
never import this module directly, only call the HTTP API.

Multi-tenancy: ONE shared Qdrant collection (config.QDRANT_COLLECTION_NAME),
not one per tenant. Every point carries a flat top-level `tenantId` payload
field (verified empirically against LlamaIndex's actual QdrantVectorStore
output, not a guess), with a tenant-optimized payload index (`is_tenant=True`
+ `hnsw_config(m=0, payload_m=16)`, per Qdrant's own multi-tenancy guidance)
so tenants' vectors are co-located on disk instead of scattered across a
single global HNSW graph. search() is the ONLY read path and it is
structurally required to filter by tenantId — there is no code path that
queries the shared collection without it. The `is_tenant` payload index is
a documented no-op on embedded/local Qdrant mode (dev); filtering
correctness still works locally regardless, the disk co-location
performance benefit only shows up on real server/cloud Qdrant.

Section-aware chunking: a file is no longer always one document. If the
file declares its own Table of Contents (a "Table of Contents" / "Contents"
line followed by a run of "1. Heading", "2. Heading", ... lines — the
pattern used by these knowledge-base exports), each TOC entry becomes its
own document before chunking, so SentenceSplitter can never blend two
different topics into one chunk. Files without that structure fall back to
being treated as one whole document, exactly as before — this can only
improve chunking quality, never make it worse, for files that don't have a
detectable TOC.

Because of this, one filename can now map to MULTIPLE underlying doc_ids
(one per detected section, or a single one for files without a TOC). The
registry tracks which doc_ids currently belong to each filename so that
re-uploading an edited file (a section renamed/removed/added) or deleting a
file cleans up every chunk that file is responsible for, not just one.
Every doc_id is prefixed "<tenantId>::..." regardless — combined with the
mandatory tenantId filter above, a delete/dedup operation for one tenant's
doc_id can never touch another tenant's points even in the shared
collection.
"""
import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from llama_index.core import Document, VectorStoreIndex
from llama_index.core.ingestion import IngestionPipeline, DocstoreStrategy
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.storage.docstore import SimpleDocumentStore
from llama_index.core.readers.file.base import SimpleDirectoryReader
from llama_index.core.schema import MetadataMode
from llama_index.core.vector_stores.types import MetadataFilters, MetadataFilter, FilterOperator, FilterCondition, VectorStoreQuery
from llama_index.embeddings.fastembed import FastEmbedEmbedding
from llama_index.vector_stores.qdrant import QdrantVectorStore
from qdrant_client import QdrantClient
from qdrant_client.http.models import Distance, VectorParams, HnswConfigDiff, KeywordIndexParams, PayloadSchemaType
from nltk.stem.porter import PorterStemmer  # pure-python, needs no nltk data download
from rank_bm25 import BM25Okapi

import config
import rerank
from query_numbers import generate_query_variants

_EXCLUDED_EMBED_KEYS = ["tenantId"]

_embed_model = None
_qdrant_client = None
_vector_store = None  # single shared store, not one per tenant
_collection_ensured = False
_docstores = {}       # tenantId -> SimpleDocumentStore (unchanged — not Qdrant)

# --- Data residency: optional per-tenant DEDICATED Qdrant ---------------
# Most tenants share the one collection above, isolated by the tenantId
# payload filter. A tenant whose tenant_meta.dataResidency.qdrantUrl is
# set gets its own client + collection instead — passed through on every
# call from the Node backend (see backend/lib/kbClient.js), never looked
# up here, since this service has no access to tenant config at all and
# isn't meant to (see db/schema-tenant-dedicated.sql's reasoning for the
# same "content plane only, not config plane" split on the Postgres side).
#
# Cached by (url, collection) so repeated calls for the same dedicated
# tenant reuse one client/store rather than reconnecting every request —
# same reasoning as the shared singleton above, just keyed.
_dedicated_clients = {}       # (url, api_key) -> QdrantClient
_dedicated_vector_stores = {} # (url, api_key, collection) -> QdrantVectorStore
_dedicated_collections_ensured = set()  # (url, collection) already set up


_embed_lock = threading.Lock()


def get_embed_model():
    global _embed_model
    if _embed_model is not None:
        return _embed_model
    # The startup warm-up thread (warmup()) and an early real request can
    # both arrive here before the model exists; without the lock they would
    # each load a separate copy (double the memory, double the load time).
    with _embed_lock:
        return _get_embed_model_locked()


def _get_embed_model_locked():
    global _embed_model
    if _embed_model is None:
        # cache_dir MUST point into the persistent volume (config.STORAGE_DIR,
        # mounted at /app/storage — see the volume mount in Railway's
        # service config), not fastembed's own default location. Without
        # this, every cold process start (Railway scaling this service
        # down after inactivity, or any redeploy) re-downloads the ONNX
        # model files from HuggingFace from scratch — the "Fetching 5
        # files..." progress bars you'd see in the boot logs — which takes
        # several seconds and was blowing straight through the KB search
        # timeout on whatever request happened to be the first one after a
        # cold start. With the cache on the persistent volume, the
        # download only ever happens once, ever, for this service.
        print(f"Loading embedding model '{config.EMBED_MODEL}', cache_dir={config.FASTEMBED_CACHE_DIR} (verify this is on the persistent volume, not an ephemeral path, if a cold start still re-downloads)")
        _embed_model = FastEmbedEmbedding(model_name=config.EMBED_MODEL, cache_dir=str(config.FASTEMBED_CACHE_DIR))
    return _embed_model


def get_qdrant_client():
    global _qdrant_client
    if _qdrant_client is None:
        if config.QDRANT_URL:
            _qdrant_client = QdrantClient(url=config.QDRANT_URL, api_key=config.QDRANT_API_KEY)
        else:
            # Embedded local mode — on-disk, no server process. Same client
            # API as the hosted case, so nothing else in this file needs to
            # branch on which mode is active.
            _qdrant_client = QdrantClient(path=str(config.QDRANT_LOCAL_PATH))
    return _qdrant_client


def _get_dedicated_client(qdrant_url: str, qdrant_api_key: str = None) -> QdrantClient:
    key = (qdrant_url, qdrant_api_key)
    if key not in _dedicated_clients:
        _dedicated_clients[key] = QdrantClient(url=qdrant_url, api_key=qdrant_api_key)
    return _dedicated_clients[key]


def _ensure_collection(client: QdrantClient, name: str):
    """Same setup as _ensure_shared_collection, generalized to run against
    ANY client/collection — the shared one or a tenant's dedicated one.
    Idempotent either way."""
    if not client.collection_exists(name):
        client.create_collection(
            collection_name=name,
            vectors_config=VectorParams(size=config.EMBED_DIM, distance=Distance.COSINE),
            hnsw_config=HnswConfigDiff(m=0, payload_m=16),
        )
    client.create_payload_index(
        collection_name=name,
        field_name="tenantId",
        field_schema=KeywordIndexParams(type=PayloadSchemaType.KEYWORD, is_tenant=True),
    )
    client.create_payload_index(
        collection_name=name,
        field_name="country",
        field_schema=KeywordIndexParams(type=PayloadSchemaType.KEYWORD),
    )
    client.create_payload_index(
        collection_name=name,
        field_name="category",
        field_schema=KeywordIndexParams(type=PayloadSchemaType.KEYWORD),
    )
    # Missing until now — delete_file()'s vector_store.delete(ref_doc_id=...)
    # filters by this exact field, and Qdrant rejects a filter on any field
    # with no index at all with a 400 (not just "slow", an outright error:
    # "Index required but not found for \"doc_id\""). This is why every
    # delete attempt was failing. create_payload_index is idempotent and
    # this function already runs on every startup, so this retroactively
    # fixes the existing collection too — no separate migration needed.
    client.create_payload_index(
        collection_name=name,
        field_name="doc_id",
        field_schema=KeywordIndexParams(type=PayloadSchemaType.KEYWORD),
    )


def _ensure_shared_collection():
    """Creates config.QDRANT_COLLECTION_NAME with the tenant-optimized
    config if it doesn't exist yet: m=0 disables the wasteful global HNSW
    graph, payload_m=16 builds per-tenant sub-graphs instead — exactly
    Qdrant's own documented multi-tenancy recommendation. Idempotent and
    cheap to call on every startup; does nothing if already set up."""
    global _collection_ensured
    if _collection_ensured:
        return
    _ensure_collection(get_qdrant_client(), config.QDRANT_COLLECTION_NAME)
    _collection_ensured = True


def get_vector_store(qdrant_url: str = None, qdrant_api_key: str = None, collection_name: str = None) -> QdrantVectorStore:
    """Returns the shared vector store by default. Pass qdrant_url (a
    tenant's dedicated instance) to get a separate, cached store pointed
    at that instance instead — collection_name defaults to
    config.QDRANT_COLLECTION_NAME even for a dedicated instance (no
    reason to require a second config value when "the same collection
    name, but on my own server" is what a dedicated instance means in
    every real case so far)."""
    if qdrant_url:
        collection = collection_name or config.QDRANT_COLLECTION_NAME
        client = _get_dedicated_client(qdrant_url, qdrant_api_key)
        ensured_key = (qdrant_url, collection)
        if ensured_key not in _dedicated_collections_ensured:
            _ensure_collection(client, collection)
            _dedicated_collections_ensured.add(ensured_key)
        store_key = (qdrant_url, qdrant_api_key, collection)
        if store_key not in _dedicated_vector_stores:
            _dedicated_vector_stores[store_key] = QdrantVectorStore(client=client, collection_name=collection)
        return _dedicated_vector_stores[store_key]

    global _vector_store
    if _vector_store is None:
        _ensure_shared_collection()
        _vector_store = QdrantVectorStore(client=get_qdrant_client(), collection_name=config.QDRANT_COLLECTION_NAME)
    return _vector_store


def _tenant_filter(tenant_id: str, country: str = None, category: str = None) -> MetadataFilters:
    filters = [MetadataFilter(key="tenantId", value=tenant_id, operator=FilterOperator.EQ)]
    if country:
        filters.append(MetadataFilter(key="country", value=country, operator=FilterOperator.EQ))
    if category:
        filters.append(MetadataFilter(key="category", value=category, operator=FilterOperator.EQ))
    return MetadataFilters(filters=filters, condition=FilterCondition.AND)


def _docstore_path(tenant_id: str) -> Path:
    return config.DOCSTORE_DIR / f"{tenant_id}.json"


def get_docstore(tenant_id: str) -> SimpleDocumentStore:
    if tenant_id not in _docstores:
        path = _docstore_path(tenant_id)
        if path.exists():
            _docstores[tenant_id] = SimpleDocumentStore.from_persist_path(str(path))
        else:
            _docstores[tenant_id] = SimpleDocumentStore()
    return _docstores[tenant_id]


def _persist_docstore(tenant_id: str):
    get_docstore(tenant_id).persist(str(_docstore_path(tenant_id)))


_registries = {}  # tenant_id -> registry dict, in-memory cache mirroring _docstores


def _registry_path(tenant_id: str) -> Path:
    return config.DOCSTORE_DIR / f"{tenant_id}_registry.json"


def _load_registry(tenant_id: str) -> dict:
    if tenant_id not in _registries:
        path = _registry_path(tenant_id)
        _registries[tenant_id] = json.loads(path.read_text()) if path.exists() else {}
    return _registries[tenant_id]


def _save_registry(tenant_id: str, registry: dict):
    # Write-through: the full file rewrite on every save is still O(total docs)
    # — that's an inherent cost of a flat-JSON-file registry, not fixed here.
    # For a tenant ingesting hundreds of files (e.g. a large multi-country KB),
    # migrating this registry to SQLite/Postgres is the real fix; this cache
    # only removes the redundant full re-read+re-parse on every ingest call.
    _registries[tenant_id] = registry
    _registry_path(tenant_id).write_text(json.dumps(registry, indent=2))


def _registry_key(filename: str, country: str = None, category: str = None) -> str:
    """Registry/doc_id identity for a file. Country/category-namespaced when
    given, so e.g. "requirements.pdf" uploaded for both UK-study and
    UK-work doesn't collide — they're tracked, stored, and re-indexed as
    fully separate entries."""
    parts = [p for p in (country, category) if p]
    return f"{'::'.join(parts)}::{filename}" if parts else filename


def _persisted_file_path(tenant_id: str, filename: str, country: str = None, category: str = None) -> Path:
    tenant_dir = config.FILES_DIR / tenant_id / (country or "_general") / (category or "_general")
    tenant_dir.mkdir(parents=True, exist_ok=True)
    return tenant_dir / filename


# ---------------------------------------------------------------------------
# Section-aware splitting.
#
# The same "N. Title" shape is used for THREE different things in these
# documents: real top-level headings ("2. Bachelor Programs"), numbered FAQ
# questions ("1. Do I need to speak German..."), and numbered sub-list items
# ("1. Public Pension Insurance..."). Splitting on every line matching that
# shape would wrongly treat FAQ questions and sub-list items as new
# top-level sections and fragment them.
#
# The fix: these documents declare their own Table of Contents up front —
# the authoritative list of what's actually a heading. We read that first,
# then only split the body on lines that exactly match one of the TOC's own
# entries. A numbered FAQ question that isn't in the TOC is correctly left
# alone, inside whichever section it belongs to.
# ---------------------------------------------------------------------------

_TOC_LABEL_RE = re.compile(r"(?im)^\s*\**\s*(table of contents|contents)\s*\**\s*$")
_NUMBERED_LINE_RE = re.compile(r"^\s*\**\s*(\d+)\\?\.\s+(\S.*?)\**\s*$")
_MIN_TOC_ENTRIES = 3  # fewer than this and it's not worth trusting as a real TOC

# Matches a Markdown heading line ("## Heading text" or "### Heading
# text"), optionally with trailing #'s (some generators/editors close
# headings that way) or trailing whitespace. Captures the level (number of
# #'s) in group 1, heading text in group 2.
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")


def _detect_toc_headings(full_text: str, max_scan_lines: int = 400) -> list:
    """Returns the ordered list of heading strings this document's own
    Table of Contents declares (heading text only, number stripped), or []
    if no reliable TOC is found — callers should treat that as "fall back
    to whole-document chunking" rather than guess."""
    lines = full_text.splitlines()[:max_scan_lines]

    start = 0
    for i, line in enumerate(lines):
        if _TOC_LABEL_RE.match(line.strip()):
            start = i + 1
            break

    headings = []
    expected = 1
    for line in lines[start:]:
        m = _NUMBERED_LINE_RE.match(line)
        if m and int(m.group(1)) == expected:
            headings.append(m.group(2).strip())
            expected += 1
        elif not line.strip():
            continue  # blank lines between TOC entries are fine
        elif headings:
            break  # the run broke — stop, whatever we collected is the TOC
        # else: haven't found the start of a numbered run yet, keep scanning

    return headings if len(headings) >= _MIN_TOC_ENTRIES else []


def _slugify(text: str, max_len: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len] or "section"


def _split_by_markdown_headings(full_text: str) -> list:
    """Splits full_text at Markdown headings. PRIMARY section-detection
    method — tries this before the numbered-TOC method below, since it's
    what virtually every hand-written or generated Markdown document
    (including every file this platform's own ingestion prep script
    produces) actually looks like, with no separate "Table of Contents"
    listing needed at all.

    Adaptive heading level: prefers h2 ("## ...") since that's the common
    convention (h1 reserved for the document's own title, appearing once
    at the top), but different sources format differently — some use h3
    throughout with no h2 at all, some use h1 for every section. Rather
    than hardcoding one level and silently failing to split anything for a
    document that consistently uses a different one, this counts how many
    headings exist at each level and picks whichever level has the most
    (minimum 2 to be worth splitting on), so a structurally different but
    still-consistent document still gets split correctly instead of
    falling back to one giant chunk."""
    lines = full_text.splitlines()
    by_level = {1: [], 2: [], 3: []}
    for i, line in enumerate(lines):
        m = _MD_HEADING_RE.match(line)
        if m:
            by_level[len(m.group(1))].append((i, m.group(2).strip()))

    # Prefer h2 on a tie with another level — it's the more common/expected
    # convention, so a document with e.g. 3 h2's and 3 h3's (a false-positive
    # h3 or two inside body text) should still split on the h2 structure.
    best_level = max((2, 3, 1), key=lambda lvl: (len(by_level[lvl]), lvl == 2))
    heading_positions = by_level[best_level]
    if len(heading_positions) < 2:
        return []

    sections = []
    for idx, (line_i, heading) in enumerate(heading_positions):
        end_line = heading_positions[idx + 1][0] if idx + 1 < len(heading_positions) else len(lines)
        body = "\n".join(lines[line_i:end_line]).strip()
        if body:
            sections.append((heading, body))

    front_matter = "\n".join(lines[: heading_positions[0][0]]).strip()
    if front_matter:
        sections.insert(0, ("Front Matter", front_matter))

    return sections


def split_into_sections(full_text: str) -> list:
    """Splits full_text into (heading, body_text) tuples. Tries, in order:
    1. Direct Markdown h2 heading splitting (_split_by_markdown_headings) —
       the common case for essentially all real content this platform
       ingests.
    2. A document's own declared numbered Table of Contents, if it has one
       (rare for Markdown, more common in PDF/DOCX-sourced text where a
       literal contents listing got preserved).
    Returns [] if neither method finds anything reliable — the caller
    should fall back to whole-document chunking rather than guess at a
    partial split."""
    md_sections = _split_by_markdown_headings(full_text)
    if md_sections:
        return md_sections

    toc_headings = _detect_toc_headings(full_text)
    if not toc_headings:
        return []

    lines = full_text.splitlines()
    heading_set = set(toc_headings)

    # Every TOC heading appears at least twice: once in the TOC listing
    # itself, once as the real body heading (possibly more, if a heading's
    # exact wording coincidentally recurs). We want the body occurrence, so
    # record every match and keep the LAST one per heading — the TOC's own
    # listing is always the earliest.
    last_index = {}
    match_count = 0
    for i, line in enumerate(lines):
        m = _NUMBERED_LINE_RE.match(line)
        if m and m.group(2).strip() in heading_set:
            last_index[m.group(2).strip()] = i
            match_count += 1

    if match_count < len(toc_headings) * 2 or len(last_index) < len(toc_headings):
        # Every heading should appear at least twice (TOC + body); if not,
        # the document's formatting doesn't match what we expect closely
        # enough to trust a split. Bail out to the safe fallback.
        return []

    ordered = sorted((last_index[h], h) for h in toc_headings)

    sections = []
    for idx, (line_i, heading) in enumerate(ordered):
        end_line = ordered[idx + 1][0] if idx + 1 < len(ordered) else len(lines)
        body = "\n".join(lines[line_i:end_line]).strip()
        if body:
            sections.append((heading, body))

    # Anything before the first real body heading (title line, the TOC
    # block itself) — keep as its own small section rather than silently
    # drop it. Low retrieval value on its own, but harmless.
    front_matter = "\n".join(lines[: ordered[0][0]]).strip()
    if front_matter:
        sections.insert(0, ("Front Matter", front_matter))

    return sections


def _unique_doc_ids(tenant_id: str, registry_key: str, full_text: str) -> tuple:
    """Returns (entries, toc_detected) where entries is
    [(doc_id, section_title_or_None, section_text), ...] for one file
    (identified by its country-namespaced registry_key). Section-split when a
    reliable TOC is found (toc_detected=True); a single whole-file doc_id
    otherwise (toc_detected=False) — callers should surface toc_detected
    rather than let a silent whole-file fallback look identical to an
    intentionally-short document."""
    sections = split_into_sections(full_text)
    if not sections:
        return [(f"{tenant_id}::{registry_key}", None, full_text)], False

    seen_slugs = {}
    out = []
    for heading, body in sections:
        slug = _slugify(heading)
        if slug in seen_slugs:
            seen_slugs[slug] += 1
            slug = f"{slug}-{seen_slugs[slug]}"
        else:
            seen_slugs[slug] = 1
        out.append((f"{tenant_id}::{registry_key}::{slug}", heading, body))
    return out, True


_RAW_TEXT_SUFFIXES = {".md", ".markdown", ".txt"}


def _extract_text(file_path: Path) -> str:
    """Text extraction for one file.

    Markdown/plain-text files are read RAW. SimpleDirectoryReader's default
    reader for .md (MarkdownReader) re-emits each section as
    "<header text>\\n<body>" with the "##" markers STRIPPED — which meant
    _split_by_markdown_headings() (the primary section splitter, written for
    exactly these files) never saw a single heading, so every Markdown upload
    silently fell back to one whole-file document and lost section-aware
    chunking (and the per-section metadata that search results and BM25 use).
    Other formats (pdf, docx, html, csv, json) still go through
    SimpleDirectoryReader unchanged.
    """
    if file_path.suffix.lower() in _RAW_TEXT_SUFFIXES:
        return file_path.read_text(encoding="utf-8", errors="replace")
    reader = SimpleDirectoryReader(input_files=[str(file_path)])
    raw_docs = reader.load_data()
    return "\n\n".join(d.text for d in raw_docs if d.text and d.text.strip())



def ingest_file(tenant_id: str, file_path: Path, original_filename: str, force: bool = False, country: str = None, category: str = None, date: str = None, qdrant_url: str = None, qdrant_api_key: str = None, collection_name: str = None) -> dict:
    """Extract, section-split, chunk, embed, and upsert one file's content
    into this tenant's Qdrant collection. Safe to call repeatedly with the
    same filename — sections whose content hasn't changed are skipped
    (cheap no-op via content-hash dedup), changed ones replace their old
    chunks, and a section that no longer exists in the new version (e.g.
    renamed or removed) has its old chunks cleaned up rather than left
    orphaned in Qdrant.

    country and category, if given, namespace this file's identity (registry
    key, doc_ids, and persisted-original path) so the same filename can be
    uploaded once per destination country and/or content category (e.g.
    "study-visa", "work-visa", "immigration-visa") without colliding, and tag
    every chunk's metadata so search() can scope to either independently. A
    file with neither is treated as tenant-general.

    force=True bypasses the unchanged-content skip for every section — used
    by the re-index endpoint, where the point is to re-run the pipeline
    (e.g. after a chunking/embedding config change) even though the source
    text hasn't changed.

    date, if given (ISO "YYYY-MM-DD"), is stored in every chunk's metadata
    and used by search() as a recency signal — e.g. a report's publication
    date, so a query like "latest poll on X" can prefer a newer report over
    an older one that merely reads as more textually similar. Optional and
    inert for tenants/files that don't set it (e.g. evergreen consultancy
    content, where recency isn't a meaningful signal).

    Persists a copy of the original file to config.FILES_DIR so a later
    re-index doesn't require asking the user to re-upload."""

    full_text = _extract_text(file_path)

    if not full_text.strip():
        return {"filename": original_filename, "status": "skipped", "reason": "No extractable text found"}

    docstore = get_docstore(tenant_id)
    vector_store = get_vector_store(qdrant_url, qdrant_api_key, collection_name)

    registry_key = _registry_key(original_filename, country, category)
    new_entries, toc_detected = _unique_doc_ids(tenant_id, registry_key, full_text)
    new_doc_ids = {doc_id for doc_id, _heading, _body in new_entries}
    if not toc_detected:
        # Not necessarily wrong — some files genuinely have no TOC — but for
        # a batch of files expected to share a similar structure (e.g. one
        # visa-type template repeated per country), this usually means that
        # file's formatting drifted enough that section-splitting couldn't
        # trust it, and it silently fell back to one whole-file chunk.
        print(f"⚠️  No reliable TOC detected for {tenant_id}/{registry_key} — ingested as a single whole-file chunk, not section-split. Check its Table of Contents formatting if this is unexpected.")

    # Clean up any doc_ids this filename owned previously but no longer
    # produces (a section was renamed, merged, or removed) — otherwise
    # those chunks stay in Qdrant forever, orphaned and still retrievable.
    registry = _load_registry(tenant_id)
    previous_doc_ids = set(registry.get(registry_key, {}).get("docIds", []))
    # Back-compat: files ingested before section-splitting (or before
    # country-namespacing) existed have no "docIds" entry, or live under
    # the plain filename key — their only doc_id was the legacy whole-file form.
    if registry_key in registry and not previous_doc_ids:
        previous_doc_ids = {f"{tenant_id}::{registry_key}"}

    stale_doc_ids = previous_doc_ids - new_doc_ids
    for stale_id in stale_doc_ids:
        vector_store.delete(ref_doc_id=stale_id)
        if docstore.document_exists(stale_id):
            docstore.delete_document(stale_id)

    if force:
        for doc_id in new_doc_ids:
            if docstore.document_exists(doc_id):
                vector_store.delete(ref_doc_id=doc_id)
                docstore.delete_document(doc_id)

    # NOTE: metadata here (besides "section") is included in each document's
    # content hash, which is exactly what powers per-section dedup above —
    # any field that changes on every call (like a fresh timestamp) would
    # make every upload look "changed" and defeat dedup entirely. "country"
    # is stable per file (like sourceFile), so it's safe to include here:
    # re-uploading the same file under a different country is *supposed* to
    # look like new content, since it now needs its own doc_ids/metadata.
    metadata = {"tenantId": tenant_id, "sourceFile": original_filename, "section": None}
    if country:
        metadata["country"] = country
    if category:
        metadata["category"] = category
    if date:
        metadata["date"] = date
    # tenantId is a routing/filter field, not content: left in, it gets
    # prepended to every chunk's embedded text as "tenantId: <id>" — pure
    # noise that dilutes every embedding identically. The OTHER metadata
    # (sourceFile, section, country, category, date) is deliberately kept in
    # the embedded text: LlamaIndex prepends it to each chunk before
    # embedding, which is what lets a chunk that only says "the fee is 4,000"
    # still match "UK study visa fees" via its section/country context.
    # (Takes effect for newly ingested/re-indexed content; excluded keys are
    # not part of the dedup hash, so this alone never forces a re-ingest.)
    documents = [
        Document(
            text=body,
            doc_id=doc_id,
            metadata={**metadata, "section": heading},
            excluded_embed_metadata_keys=_EXCLUDED_EMBED_KEYS,
            excluded_llm_metadata_keys=_EXCLUDED_EMBED_KEYS,
        )
        for doc_id, heading, body in new_entries
    ]

    pipeline = IngestionPipeline(
        transformations=[
            SentenceSplitter(chunk_size=config.CHUNK_SIZE, chunk_overlap=config.CHUNK_OVERLAP),
            get_embed_model(),
        ],
        docstore=docstore,
        vector_store=vector_store,
        docstore_strategy=DocstoreStrategy.UPSERTS,
    )

    nodes = pipeline.run(documents=documents)
    _persist_docstore(tenant_id)

    # Keep a copy of the original for future re-index — do this AFTER a
    # successful pipeline run, not before, so a bad upload never overwrites
    # a previously-good stored copy.
    try:
        dest = _persisted_file_path(tenant_id, original_filename, country, category)
        if str(file_path) != str(dest):
            shutil.copyfile(file_path, dest)
    except OSError as e:
        print(f"⚠️  Could not persist original file for {tenant_id}/{registry_key}: {e}")

    status = "ingested" if (nodes or stale_doc_ids) else "unchanged"
    if status == "ingested":
        # Timestamps/character counts/docIds live here, OUTSIDE each
        # Document's metadata, so they never affect the content hash used
        # for dedup.
        registry[registry_key] = {
            "filename": original_filename,
            "country": country,
            "category": category,
            "date": date,
            "ingestedAt": datetime.now(timezone.utc).isoformat(),
            "characters": len(full_text),
            "sections": len(new_entries),
            "tocDetected": toc_detected,
            "docIds": sorted(new_doc_ids),
        }
        _save_registry(tenant_id, registry)

    return {
        "filename": original_filename,
        "country": country,
        "category": category,
        "date": date,
        "status": status,
        "chunksWritten": len(nodes),
        "sections": len(new_entries),
        "tocDetected": toc_detected,
    }


def reindex_file(tenant_id: str, filename: str, country: str = None, category: str = None, qdrant_url: str = None, qdrant_api_key: str = None, collection_name: str = None) -> dict:
    """Re-run ingestion using the persisted original — no re-upload needed."""
    stored_path = _persisted_file_path(tenant_id, filename, country, category)
    if not stored_path.exists():
        return {"filename": filename, "country": country, "category": category, "status": "error", "reason": "No stored original found — this file needs to be re-uploaded once before it can be re-indexed."}
    # Pull the previously-stored date back out of the registry — reindex
    # doesn't take a date param of its own (nothing about re-running the
    # pipeline on unchanged source text should change the report's actual
    # publication date), so carry forward whatever was set at ingest time.
    registry = _load_registry(tenant_id)
    registry_key = _registry_key(filename, country, category)
    date = registry.get(registry_key, {}).get("date")
    return ingest_file(tenant_id, stored_path, filename, force=True, country=country, category=category, date=date, qdrant_url=qdrant_url, qdrant_api_key=qdrant_api_key, collection_name=collection_name)


def delete_file(tenant_id: str, filename: str, country: str = None, category: str = None, qdrant_url: str = None, qdrant_api_key: str = None, collection_name: str = None) -> dict:
    registry = _load_registry(tenant_id)
    registry_key = _registry_key(filename, country, category)
    doc_ids = set(registry.get(registry_key, {}).get("docIds", []))
    # Back-compat: files ingested before section-splitting (or before
    # country/category-namespacing) existed have no "docIds" entry, or a
    # plain filename key with no country/category — their only doc_id was
    # the legacy whole-file form.
    if registry_key in registry and not doc_ids:
        doc_ids = {f"{tenant_id}::{registry_key}"}
    elif registry_key not in registry:
        # Not in the registry (e.g. a previous partial/failed ingest) —
        # still try the legacy id, in case there's something to clean up.
        doc_ids = {f"{tenant_id}::{registry_key}"}

    vector_store = get_vector_store(qdrant_url, qdrant_api_key, collection_name)
    docstore = get_docstore(tenant_id)
    found = False
    for doc_id in doc_ids:
        vector_store.delete(ref_doc_id=doc_id)
        if docstore.document_exists(doc_id):
            docstore.delete_document(doc_id)
            found = True
    if found:
        _persist_docstore(tenant_id)

    if registry_key in registry:
        del registry[registry_key]
        _save_registry(tenant_id, registry)
        found = True

    stored_path = _persisted_file_path(tenant_id, filename, country, category)
    if stored_path.exists():
        stored_path.unlink()
        found = True

    return {"filename": filename, "country": country, "category": category, "status": "deleted" if found else "not_found"}


def list_files(tenant_id: str) -> list:
    registry = _load_registry(tenant_id)
    out = [
        {
            # Back-compat: pre-country/category entries stored the plain
            # filename as the registry key and have no "filename"/"country"/
            # "category" fields.
            "filename": meta.get("filename", key),
            "country": meta.get("country"),
            "category": meta.get("category"),
            "date": meta.get("date"),
            "ingestedAt": meta["ingestedAt"],
            "characters": meta["characters"],
            "sections": meta.get("sections", 1),
            "tocDetected": meta.get("tocDetected"),
        }
        for key, meta in registry.items()
    ]
    return sorted(out, key=lambda f: f["ingestedAt"] or "", reverse=True)


_RRF_K = 60  # standard constant from the original RRF paper; not worth tuning per-tenant

# Recency boost: for tenants that set a per-chunk "date" (see ingest_file),
# nudges more recently-dated content up in the ranking — without this, "the
# latest poll on X" ranks purely on text similarity, and an older report
# that happens to phrase things closer to the query can easily outrank a
# newer, more relevant one. Deliberately small relative to the RRF terms
# above (each worth up to ~1/61 ≈ 0.016, and a chunk can earn that twice —
# once per list) so this can only break close ties or nudge similarly-
# relevant results, never override a genuinely better topical match with a
# worse but newer one. Inert (contributes 0) for any chunk with no "date"
# metadata, so tenants that never set dates (e.g. evergreen consultancy
# content) see no behavior change at all.
_RECENCY_WEIGHT = 0.012
_RECENCY_HALF_LIFE_DAYS = 365
_EXPLICIT_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def _recency_boost(date_str: str, query: str) -> float:
    if not date_str:
        return 0.0
    # A query naming a specific year is explicitly asking about that period
    # ("what did the 2019 survey find") — boosting toward "newest" would
    # actively fight the user's actual request, so skip it entirely rather
    # than applying a boost that works against the query.
    if _EXPLICIT_YEAR_RE.search(query):
        return 0.0
    try:
        published = datetime.fromisoformat(date_str.strip())
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    age_days = max((datetime.now(timezone.utc) - published).days, 0)
    decay = 0.5 ** (age_days / _RECENCY_HALF_LIFE_DAYS)
    return _RECENCY_WEIGHT * decay


# --- Lexical tokenization (BM25 side of hybrid search) -------------------
# Real Porter stemming instead of the old hand-rolled plural stripper (which
# mangled words — "business" -> "busines" is fine, but "analysis"/"status"
# style words and -ing/-ed forms were never handled), plus stopword removal:
# BM25 is run over a tiny candidate pool (20-30 chunks), where common words
# like "the"/"of"/"is" carry no signal but still add noise to the ranking.
# Deliberately NOT stripping "uk"/"us"/"no"/"not" — country codes and
# negations matter in this domain.
_porter = PorterStemmer()
_STOPWORDS = frozenset(
    "a an the and or of to in on for with is are was were be been being it its this that these those "
    "as at by from do does did i you we they he she my your our their can will would should could "
    "what which who whom how when where there about if than then so but into over under also any "
    "some such have has had get got me".split()
)  # note: "us" (United States) is intentionally NOT a stopword


@lru_cache(maxsize=50000)
def _stem(word: str) -> str:
    return _porter.stem(word)


def _tokenize(text: str) -> list:
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOPWORDS]


# --- Query embedding cache -------------------------------------------------
# Embedding a query is the main CPU cost of a search on a small model, and
# real traffic repeats itself (starter chips, FAQ-style questions, number
# variants shared between queries). Keyed on the exact query text; the model
# is fixed for the life of the process, so entries never go stale.
@lru_cache(maxsize=1024)
def _embed_query_cached(text: str) -> tuple:
    return tuple(get_embed_model().get_query_embedding(text))


def _retrieve(vector_store, embedding, query_text: str, filters, k: int) -> list:
    """One vector-store query, using a precomputed embedding. Returns
    [(node, cosine_similarity), ...]. Calls the vector store directly
    instead of building a VectorStoreIndex + retriever on every request.

    SECURITY NOTE — query_str is required here, not cosmetic.
    llama-index-vector-stores-qdrant's _build_query_filter() starts with
    `if not query.doc_ids and not query.query_str: return None`, i.e. a
    query with metadata filters but NO query_str is sent to Qdrant with NO
    FILTER AT ALL — which in this service means searching every tenant's
    data. VectorIndexRetriever always sets query_str, which is why the old
    retriever-based code never hit this; a direct call must do the same.
    search() additionally re-checks every returned node (see _in_scope), so a
    future library change to this behaviour can't silently leak across
    tenants."""
    res = vector_store.query(VectorStoreQuery(query_embedding=list(embedding), query_str=query_text, similarity_top_k=k, filters=filters))
    nodes = res.nodes or []
    sims = res.similarities or [0.0] * len(nodes)
    return list(zip(nodes, sims))


def _in_scope(node, tenant_id: str, country: str = None, category: str = None) -> bool:
    """Defense in depth for multi-tenancy: independent of whatever the
    vector store did with the query filter, never let a chunk through that
    doesn't belong to this tenant (and country/category when requested)."""
    md = node.metadata or {}
    if md.get("tenantId") != tenant_id:
        return False
    if country and md.get("country") != country:
        return False
    if category and md.get("category") != category:
        return False
    return True


# Re-ranking by the cross-encoder gets a tiny recency nudge so tenants who
# set document dates keep that behaviour with the reranker on. Cross-encoder
# scores are logits (roughly -10..+10) and _recency_boost tops out at 0.012,
# so x100 is at most ~1.2 points: enough to break near-ties, never enough to
# put a stale chunk above a clearly better answer.
_RERANK_RECENCY_SCALE = 100


def search(tenant_id: str, query: str, top_k: int = 5, country: str = None, category: str = None, qdrant_url: str = None, qdrant_api_key: str = None, collection_name: str = None, timings: dict = None) -> list:
    """`timings`, if a dict is passed, is filled with per-stage milliseconds
    (embed / vector / lexical / rerank / total) so slow searches can be
    attributed to a stage instead of guessed at."""
    t_start = time.perf_counter()
    vector_store = get_vector_store(qdrant_url, qdrant_api_key, collection_name)
    # This filter is not optional — search() is the only read path against
    # the shared collection, and every call must be scoped to one tenant.
    # country/category, when given, narrow further (a general/untagged doc
    # won't match either filter, by design: pass None from the caller if you
    # want the full tenant-wide result set instead).
    filters = _tenant_filter(tenant_id, country, category)

    # Retrieve a wider candidate pool than top_k — BM25 and the optional
    # reranker below reorder WITHIN this pool, they can't rescue a relevant
    # chunk vector search never surfaced. 4x top_k (capped at 30, floor of
    # 20) is enough headroom without fetching the tenant's corpus per turn.
    candidate_k = min(max(top_k * 4, 20), 30)

    # Number-form side job (see query_numbers.py): survey/poll chunks mix
    # "20%" and "twenty percent" and embeddings don't reliably bridge the
    # two, so we retrieve for a small set of number-normalized variants of
    # the query and merge by node id, keeping each node's best similarity.
    variants = generate_query_variants(query)
    t0 = time.perf_counter()
    embeddings = [_embed_query_cached(v) for v in variants]
    t_embed = time.perf_counter()

    # Against a remote Qdrant each query is a network round trip, so run the
    # variants concurrently. Embedded local mode (dev) stays sequential: its
    # client isn't documented as thread-safe.
    jobs_ = list(zip(variants, embeddings))
    if len(jobs_) > 1 and (qdrant_url or config.QDRANT_URL):
        with ThreadPoolExecutor(max_workers=min(len(jobs_), 4)) as pool:
            per_variant = list(pool.map(lambda ve: _retrieve(vector_store, ve[1], ve[0], filters, candidate_k), jobs_))
    else:
        per_variant = [_retrieve(vector_store, e, v, filters, candidate_k) for v, e in jobs_]

    t_vector = time.perf_counter()
    best_by_node = {}  # node_id -> (node, best cosine similarity)
    for hits in per_variant:
        for node, sim in hits:
            if not _in_scope(node, tenant_id, country, category):
                continue
            existing = best_by_node.get(node.node_id)
            if existing is None or (sim or 0) > (existing[1] or 0):
                best_by_node[node.node_id] = (node, sim or 0.0)

    if not best_by_node:
        if timings is not None:
            timings.update({"embedMs": round((t_embed - t0) * 1000, 1), "vectorMs": round((t_vector - t_embed) * 1000, 1), "lexicalMs": 0.0, "rerankMs": 0.0, "totalMs": round((time.perf_counter() - t_start) * 1000, 1)})
        return []

    # --- Hybrid rerank: fuse vector rank with BM25 (lexical) rank -----
    # Vector similarity alone routinely misses exact matches on program
    # names, specific figures, or country names — the embedding puts them
    # "near" the right neighborhood but a lexically-exact chunk can still
    # rank below a merely-topically-similar one. BM25 fixes that for exact
    # terms; RRF is used to combine the two rankings (rather than trying to
    # average two differently-scaled scores, vector cosine similarity and
    # BM25 term-frequency scores aren't on comparable scales at all) —
    # it only cares about each node's RANK in each list, not its raw score.
    candidate_ids = list(best_by_node.keys())
    vector_ranked_ids = sorted(candidate_ids, key=lambda nid: best_by_node[nid][1], reverse=True)

    # BM25 sees the same text the embedder saw (chunk + its section/country/
    # source metadata), so a query for "Canada fees" can lexically match a
    # chunk whose body never repeats the country name.
    corpus_tokens = [_tokenize(best_by_node[nid][0].get_content(metadata_mode=MetadataMode.EMBED)) for nid in candidate_ids]
    bm25_best_score = {nid: 0.0 for nid in candidate_ids}
    if any(corpus_tokens):  # BM25Okapi divides by average doc length: all-empty corpus would crash
        bm25 = BM25Okapi(corpus_tokens)
        for variant in variants:
            q_tokens = _tokenize(variant)
            if not q_tokens:
                continue
            for nid, score in zip(candidate_ids, bm25.get_scores(q_tokens)):
                if score > bm25_best_score[nid]:
                    bm25_best_score[nid] = score
    bm25_ranked_ids = sorted(candidate_ids, key=lambda nid: bm25_best_score[nid], reverse=True)

    fused_scores = {}
    for rank, nid in enumerate(vector_ranked_ids):
        fused_scores[nid] = fused_scores.get(nid, 0.0) + 1.0 / (_RRF_K + rank + 1)
    for rank, nid in enumerate(bm25_ranked_ids):
        fused_scores[nid] = fused_scores.get(nid, 0.0) + 1.0 / (_RRF_K + rank + 1)

    # Recency boost — see _recency_boost's comment above _RRF_K for why this
    # is safe to always apply (inert with no "date" metadata, small relative
    # to the RRF terms, skipped when the query names an explicit year).
    recency = {nid: _recency_boost(best_by_node[nid][0].metadata.get("date"), query) for nid in candidate_ids}
    for nid in candidate_ids:
        fused_scores[nid] += recency[nid]

    # RRF ties exactly when two nodes simply swap rank position between the
    # two lists (rank0+rank1 and rank1+rank0 sum to the same score) — a
    # real, expected property of RRF, not a bug. Break those ties toward
    # whichever node has the stronger raw BM25 signal: an exact lexical
    # match is a more specific, more confident signal than a marginal
    # difference in vector similarity, which is exactly the case this
    # rerank exists to catch.
    ordered_ids = sorted(
        fused_scores.keys(),
        key=lambda nid: (fused_scores[nid], bm25_best_score[nid]),
        reverse=True,
    )

    # --- Optional cross-encoder rerank (off unless KB_RERANK_MODEL set) ---
    # Re-scores the best fused candidates by reading query + chunk together.
    # rerank.rerank() returns None when the model is off/not loaded yet, in
    # which case the hybrid ordering above stands untouched.
    t_lexical = time.perf_counter()
    rerank_scores = {}
    pool_size = max(config.RERANK_POOL, top_k)
    pool_ids = ordered_ids[:pool_size]
    scores = rerank.rerank(query, [best_by_node[nid][0].get_content(metadata_mode=MetadataMode.EMBED) for nid in pool_ids])
    if scores is not None:
        rerank_scores = dict(zip(pool_ids, scores))
        reranked = sorted(pool_ids, key=lambda nid: rerank_scores[nid] + _RERANK_RECENCY_SCALE * recency[nid], reverse=True)
        ordered_ids = reranked + ordered_ids[pool_size:]

    t_rerank = time.perf_counter()

    # --- Relevance floors (both disabled by default) ---------------------
    # Without a floor the top_k chunks are ALWAYS injected into the prompt,
    # even for an off-topic question where none of them is relevant — which
    # gives the LLM confident-looking "source material" to hallucinate from.
    def _keep(nid: str) -> bool:
        if config.MIN_VECTOR_SCORE > 0 and best_by_node[nid][1] < config.MIN_VECTOR_SCORE:
            return False
        if config.MIN_RERANK_SCORE is not None and rerank_scores and rerank_scores.get(nid, float("-inf")) < config.MIN_RERANK_SCORE:
            return False
        return True

    final_ids = [nid for nid in ordered_ids if _keep(nid)][:top_k]
    out = []
    for nid in final_ids:
        node = best_by_node[nid][0]
        item = {
            "text": node.get_content(),
            "score": round(fused_scores[nid], 5),
            "vectorScore": round(best_by_node[nid][1], 4),
            "sourceFile": node.metadata.get("sourceFile"),
            "section": node.metadata.get("section"),
            "country": node.metadata.get("country"),
            "category": node.metadata.get("category"),
            "date": node.metadata.get("date"),
        }
        if nid in rerank_scores:
            item["rerankScore"] = round(rerank_scores[nid], 4)
        out.append(item)
    if timings is not None:
        timings.update({
            "embedMs": round((t_embed - t0) * 1000, 1),
            "vectorMs": round((t_vector - t_embed) * 1000, 1),
            "lexicalMs": round((t_lexical - t_vector) * 1000, 1),
            "rerankMs": round((t_rerank - t_lexical) * 1000, 1),
            "totalMs": round((time.perf_counter() - t_start) * 1000, 1),
            "reranked": bool(rerank_scores),
        })
    return out


# --- Startup warm-up --------------------------------------------------------
_warm = {"state": "idle", "seconds": None, "error": None}


def warmup() -> None:
    """Load the embedding model, run one inference, open the Qdrant
    connection and (if enabled) load the reranker — in the calling thread.
    app.py runs this in a background thread at boot so the FIRST real chat
    request after a cold start doesn't pay model-load time (the cause of the
    'KB search timed out on the first message of a new conversation' problem
    that kbClient.js's retry was papering over). Never raises."""
    if _warm["state"] in ("warming", "ready"):
        return
    _warm["state"] = "warming"
    started = time.perf_counter()
    try:
        model = get_embed_model()
        model.get_query_embedding("warmup")
        model.get_text_embedding("warmup")
        try:
            get_vector_store()
        except Exception as e:  # Qdrant briefly unreachable at boot must not block model warm-up
            print(f"⚠️  Warm-up: could not reach Qdrant yet ({e}); will retry on first request.")
        rerank.warmup()
        _warm["state"] = "ready"
    except Exception as e:  # noqa: BLE001
        _warm["state"] = "failed"
        _warm["error"] = f"{type(e).__name__}: {e}"
        print(f"⚠️  Warm-up failed: {_warm['error']}")
    finally:
        _warm["seconds"] = round(time.perf_counter() - started, 2)


def warm_status() -> dict:
    return {**_warm, "reranker": rerank.status()}

# RAG quality / speed / consistency upgrade

## Deploying from zero (recommended)

Follow `deploy/hetzner/README.md`: one server running Caddy (HTTPS) + backend + KB service + Qdrant via
`docker compose`. Built for speed: models are baked into the image (no downloads at runtime), the
backend waits for the KB service to be warm, Qdrant is on the same host (sub-millisecond hops), the
reranker is on by default (`KB_RERANK_MODEL`, fails open), Caddy flushes streamed tokens immediately,
and every search reports per-stage timings. For a fresh install the "Rollout" step below (reindex)
does not apply: there is nothing to migrate. Docker itself could not be run in the build sandbox, so
treat the first `docker compose up` as the first real test of the container setup.

Measure on your own server: `docker compose exec kb-service python scripts/bench_search.py --tenant <id>`.

## Rollout for an EXISTING deployment (skip for a fresh install)

1. Deploy kb-service and backend.
2. **Click Reindex on every uploaded file** (admin panel). This is what activates
   section-aware chunking for `.md` files and removes `tenantId` noise from embeddings.
   Verified upgrade path: a whole-file `.md` (1 chunk) becomes one chunk per section, old
   chunks are removed (no orphans), date and country are preserved.
3. Write 30-50 real questions (see `kb-service/eval/questions.example.json`, include a few
   `"negative": true` ones the KB can't answer) and run:
   `python kb-service/eval/eval_retrieval.py your-questions.json --base-url <kb-url> --api-key <key>`
4. Pin your OpenRouter provider (see "Answer consistency" below).

## Bugs fixed

| Bug | Effect | Fix |
|---|---|---|
| `.md` read via LlamaIndex `MarkdownReader`, which strips `##` | Heading-based section splitting never ran for Markdown; every `.md` was one whole-file chunk with no section metadata | `.md`/`.markdown`/`.txt` read as raw text (`_extract_text`) |
| `/reindex` passed args positionally, shifted by one after `category` | Qdrant URL went into `date`, API key into `qdrant_url`, collection into `qdrant_api_key`; dedicated-Qdrant tenants reindexed to the wrong place; every reindex dropped the date (and recency boost) | Keyword args at all 3 call sites; date carried forward from the registry |
| `tenantId` embedded as text in every chunk | Identical noise diluting every embedding | `excluded_embed_metadata_keys=["tenantId"]` (does not change the dedup hash) |
| `EMBED_DIM = 384` hardcoded | Changing `KB_EMBED_MODEL` to any non-384-dim model breaks the collection | Resolved from the model catalogue, or `KB_EMBED_DIM` |
| Possible double model load (warm-up thread vs first request) | 2x memory and load time | Lock around model load |

## Quality

- Direct vector-store query (no per-request index rebuild), query-embedding LRU cache, number-variant queries run concurrently against remote Qdrant.
- BM25: real Porter stemmer + stopwords (`us`/`uk`/`no`/`not` kept); BM25 sees section/country metadata; no crash on all-empty corpus.
- Follow-up detection for the search query (`kbClient.buildSearchQuery`): the previous user turn is only folded in for short/anaphoric follow-ups, capped at 300 chars. Self-contained questions are searched as-is.
- One shared KB system-message builder for web and WhatsApp (WhatsApp previously lacked the country-scoping rule).
- Results now include `vectorScore` (and `rerankScore` with the reranker on), plus a `timings` object (embed/vector/lexical/rerank/total ms). `GET /ready` is the readiness probe.
- **Tenant isolation hardened**: queries always send `query_str` (llama-index-vector-stores-qdrant 0.3.0 silently drops all filters when it is empty), and every returned chunk is re-checked against `tenantId`/country/category in Python. Regression tests included.

## Speed

- Background warm-up at boot (embedding model, Qdrant connection, optional reranker); `/health` -> `warm.state` = `idle|warming|ready|failed`. Disable with `KB_WARMUP_ON_STARTUP=0`.
- `KB_FAST_TIMEOUT_MS` (default 10000) and `KB_FAST_RETRIES` (default 1) on the Node side. With warm-up, an always-on KB service (e.g. a VPS) can safely use e.g. 4000 / 1.

## Answer consistency (the "answers change over time" problem)

Causes found in the code, and the switches for each:

1. **No provider pinning.** OpenRouter picks a different upstream host per request; hosts differ in quantization and defaults. Per provider entry in a tenant file:
   ```json
   "provider": {
     "models": ["your/model"],
     "routing": { "order": ["Fireworks"], "allow_fallbacks": false },
     "temperature": 0.2,
     "seed": 7
   }
   ```
   or deployment-wide: `OPENROUTER_ROUTING={"order":["Fireworks"],"allow_fallbacks":false}`.
   Only documented keys are forwarded (`order, only, ignore, quantizations, allow_fallbacks, require_parameters, data_collection, sort`). Verify names against OpenRouter's current provider-routing docs. Nothing is sent unless configured.
2. **Free safety-net models silently appended** for tenants without their own model list (different models, different style whenever the primary is rate-limited). Set `OPENROUTER_SAFETY_NET_MODELS=` (empty) to disable, or a comma list to replace.
3. **Which model really answered was not logged.** Conversation logs now include `servedBy`, and each successful attempt records `servedModel` and `servedBy`.

## New environment variables

| Var | Service | Default | Purpose |
|---|---|---|---|
| `KB_RERANK_MODEL` | kb-service | empty (off) | Cross-encoder, e.g. `Xenova/ms-marco-MiniLM-L-6-v2`. Needs `fastembed>=0.4.2` (not pinned here); reindex after bumping fastembed |
| `KB_RERANK_POOL` | kb-service | 20 | Candidates the reranker re-scores |
| `KB_MIN_VECTOR_SCORE` | kb-service | 0 (off) | Drop chunks below this cosine similarity |
| `KB_MIN_RERANK_SCORE` | kb-service | unset (off) | Drop chunks below this reranker score |
| `KB_EMBED_DIM` | kb-service | auto | Override embedding size |
| `KB_WARMUP_ON_STARTUP` | kb-service | 1 | Background model warm-up |
| `FASTEMBED_CACHE_DIR` | kb-service | `$KB_STORAGE_DIR/fastembed_cache` | Where models live (the Docker image bakes them into `/models`) |
| `KB_FAST_TIMEOUT_MS` / `KB_FAST_RETRIES` | backend | 10000 / 1 (compose: 4000 / 1) | Live-chat KB search budget |
| `OPENROUTER_ROUTING` | backend | unset | Default provider routing JSON |
| `OPENROUTER_SAFETY_NET_MODELS` | backend | the two free models | Comma list; empty disables |

Everything that changes ranking or behaviour beyond the bug fixes (reranker, floors, routing) is **off until you set it**.

## Tests

- `cd kb-service && pip install pytest httpx && python -m pytest tests -q` (29 tests; fake embedder, no network; passes on fastembed 0.3.6 and 0.10.0)
- `cd backend && npm test` (76 tests: the original 62 + 14 new)

## Not done / not verified

- No real-model latency or quality numbers (HuggingFace was unreachable in the build sandbox). The reranker is tested for plumbing and fail-open behaviour only.
- Threaded variant search is tested against a local store, not a live Qdrant server.
- `fastembed` is now pinned to 0.10.0 (adds the reranker); verified to install with the other pins and to reach the real model-download step with valid arguments, but no model could be downloaded here.
- Docker/compose/Caddy files are validated (YAML, variables, shell syntax) but were never run.
- Full-stack check done instead: the real Node server + real KB service + a mock OpenRouter (routing pin, KB injection, cache, follow-up queries, `servedBy`/`kbTimings` logging all verified).
- Not implemented: semantic response cache, LLM-based query rewriting, corpus-wide sparse/BM25 index in Qdrant, Postgres/Redis in the compose stack (the backend runs fine on its file store for a single server).

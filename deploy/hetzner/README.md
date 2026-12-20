# Deploy from zero on a Hetzner server

One server runs everything: **Caddy** (HTTPS) → **backend** (Node) → **KB service** (Python, embeddings + reranker) → **Qdrant**.
Only Caddy is reachable from the internet. Models are baked into the Docker image at build time, so restarts are fast and never download anything.

> Written and checked without access to Docker or a real server (the YAML, scripts and variables are validated; the app code is tested end to end with a mock LLM). Expect to fix a small thing or two on the first `docker compose up`, and read "First start" below.

## 1. Create the server
- Ubuntu 24.04. Start with **4 vCPU / 8 GB RAM**; 4 GB can work for a first test. (Estimate, not a measurement: the KB service with both models is the hungriest part, roughly 1–2 GB. Check `docker stats` after loading your data.)
- Prefer **dedicated-vCPU** types if you can: the embedding model and reranker are CPU-bound, and shared vCPUs make the slowest 5% of answers slower.
- Choose the location closest to most of your visitors (and check which locations offer the type you want). Everything else on the request path is the LLM provider, so don't agonise.
- Add your SSH key. Optionally also create a Hetzner Cloud Firewall allowing only TCP 22, 80, 443 and UDP 443.

## 2. DNS
Create an **A record** (`chat.yourdomain.com` → server IP) *before* starting. Caddy needs it to get the HTTPS certificate.

## 3. Install Docker
```bash
ssh root@SERVER_IP
curl -fsSL https://get.docker.com | sh
```

## 4. Get the code and configure
```bash
git clone <your-repo-url> app && cd app/deploy/hetzner      # or scp/rsync the project folder
cp .env.example .env
nano .env        # fill DOMAIN, OPENROUTER_API_KEY, ADMIN_PASSWORD, and the two secrets
openssl rand -hex 32   # run twice: ADMIN_SESSION_SECRET and KB_SERVICE_API_KEY
```

## 5. Start
```bash
docker compose up -d --build
docker compose ps
docker compose logs -f kb-service     # wait for "Reranker ready" / models loaded
```
**First start** builds three images and downloads the models (several minutes). The backend deliberately waits until the KB service reports ready, so `backend` shows "waiting" until then. If `kb-service` keeps restarting, `docker compose logs kb-service` will say why (usually a model name typo or no disk space).

Check: `curl https://chat.yourdomain.com/api/health` → `"status":"ok"`, then open `https://chat.yourdomain.com/admin`.

## 6. Load your knowledge base
Admin panel → **Knowledge** → upload files (use **Markdown/.md with `##` headings** where you can: they are split per section, which makes answers more precise). Watch `docker compose logs -f kb-service` while it ingests.

## 7. Measure speed (do this once with real data)
```bash
docker compose exec kb-service python scripts/bench_search.py --tenant YOUR_TENANT --n 60 --concurrency 4
```
Read `client_ms` p50/p95 and `server_stage_mean_ms`. What to do:

| If this stage is high | Meaning | Fix |
|---|---|---|
| `rerankMs` | cross-encoder CPU cost | lower `KB_RERANK_POOL` (e.g. 10), or set `KB_RERANK_MODEL=` (empty) and rebuild |
| `embedMs` | CPU starved | bigger/dedicated-vCPU server; check `docker stats` |
| `vectorMs` | Qdrant slow | check Qdrant container memory/disk |

Every real chat also logs per-stage times (`kbTimings`) and the model/host that answered (`servedBy`) in the backend conversation log.

**What usually dominates chat speed is the LLM's time-to-first-token, not retrieval.** Biggest levers, in order:
1. Pick a fast model, and either pin a fast host (`OPENROUTER_ROUTING={"order":["<host>"],"allow_fallbacks":false}`) or ask OpenRouter for the lowest latency (`{"sort":"latency"}`). Compare 3–4 candidates on your own questions.
2. Repeated first-turn questions are already served from cache with no LLM call.
3. Keep prompts lean: fewer retrieved chunks and shorter history mean less to read before the first token.

## 8. Calibrate answer quality
Make a copy of `kb-service/eval/questions.example.json`, fill it with 30–50 real questions (add a few `"negative": true` ones the KB can't answer), then:
```bash
docker compose cp my_questions.json kb-service:/tmp/q.json
docker compose exec kb-service python eval/eval_retrieval.py /tmp/q.json
```
(The API key is read from the container's own environment.) It prints hit@k and suggests values for `KB_MIN_RERANK_SCORE` / `KB_MIN_VECTOR_SCORE`: a floor that stops irrelevant chunks being shown to the LLM. Put them in `.env`, then `docker compose up -d`.

## 9. Operate
- **Update:** `git pull && docker compose up -d --build`
- **Back up** (stops KB + Qdrant for a few seconds): `./backup.sh`; put it in cron, e.g. `0 3 * * * /root/app/deploy/hetzner/backup.sh /root/backups`. Copy backups off the server too.
- **Logs:** `docker compose logs -f backend` (rotated automatically, 10 MB × 3 per service).
- **Change embedding/reranker model:** edit `.env`, `docker compose up -d --build`, then **Reindex every file** in the admin panel (old vectors came from the old model).

## Troubleshooting
| Symptom | Likely cause |
|---|---|
| Browser shows a certificate error | DNS not pointing at the server yet, or ports 80/443 blocked |
| Answers appear all at once instead of streaming | something between you and Caddy is buffering; the Caddyfile already disables it |
| Chat answers ignore the knowledge base | `docker compose logs backend` for `kb_search_failed`; check `/api/admin/status` in the admin UI |
| `backend` never starts | `kb-service` not healthy yet (see its logs) |
| Everyone is rate-limited together | the backend must see real client IPs; it is configured for one proxy hop (Caddy), so don't put another proxy/CDN in front without changing `trust proxy` |

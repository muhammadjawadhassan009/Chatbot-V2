/**
 * kbClient.js — the ONLY place in the Node backend that talks to the KB
 * Service directly. Every function here returns a structured result
 * ({ ok: true, data } or { ok: false, error, status }) and NEVER throws —
 * callers (the admin routes in server.js) can always respond sensibly
 * without a try/catch pyramid, and a KB Service outage degrades to a clear
 * error message instead of a 500.
 *
 * KB_SERVICE_API_KEY lives only in this process's environment — it's
 * attached to every outgoing request here and never appears in any
 * response sent back to the browser.
 */
const KB_SERVICE_URL = process.env.KB_SERVICE_URL || null;
const KB_SERVICE_API_KEY = process.env.KB_SERVICE_API_KEY || null;
const TIMEOUT_MS = 15_000;
const FAST_TIMEOUT_MS = Number(process.env.KB_FAST_TIMEOUT_MS) || 10_000;
const FAST_RETRIES = process.env.KB_FAST_RETRIES !== undefined && process.env.KB_FAST_RETRIES !== "" && Number.isInteger(Number(process.env.KB_FAST_RETRIES)) ? Math.max(0, Number(process.env.KB_FAST_RETRIES)) : 1;
const MAX_RETRIES = 2; // total attempts = 1 + MAX_RETRIES, only for network errors / 5xx — never for 4xx

function isConfigured() {
  return Boolean(KB_SERVICE_URL);
}

async function request(method, path, { body, formData, retries = MAX_RETRIES, timeoutMs = TIMEOUT_MS } = {}) {
  if (!isConfigured()) {
    return { ok: false, error: "KB Service is not configured (KB_SERVICE_URL unset).", status: 503 };
  }

  const url = `${KB_SERVICE_URL.replace(/\/$/, "")}${path}`;
  const headers = {};
  if (KB_SERVICE_API_KEY) headers["x-api-key"] = KB_SERVICE_API_KEY;
  if (body) headers["content-type"] = "application/json";

  let lastError;
  for (let attempt = 0; attempt <= retries; attempt++) {
    try {
      const res = await fetch(url, {
        method,
        headers,
        body: formData || (body ? JSON.stringify(body) : undefined),
        signal: AbortSignal.timeout(timeoutMs),
      });

      let data = null;
      try {
        data = await res.json();
      } catch {
        // non-JSON response body — leave data null, status/ok still meaningful
      }

      if (!res.ok) {
        // Retry on 5xx (transient) but never on 4xx (won't fix itself on retry)
        if (res.status >= 500 && attempt < retries) {
          lastError = `KB Service ${res.status}${data?.detail ? `: ${data.detail}` : ""}`;
          await new Promise((r) => setTimeout(r, 300 * (attempt + 1)));
          continue;
        }
        return { ok: false, error: data?.detail || `KB Service returned ${res.status}`, status: res.status };
      }

      return { ok: true, data };
    } catch (err) {
      lastError = err.name === "TimeoutError" ? "KB Service request timed out" : `KB Service unreachable: ${err.message}`;
      if (attempt < retries) {
        await new Promise((r) => setTimeout(r, 300 * (attempt + 1)));
        continue;
      }
    }
  }

  return { ok: false, error: lastError || "KB Service request failed", status: 503 };
}

async function health() {
  return request("GET", "/health", { retries: 0 }); // health checks shouldn't hang around retrying
}

async function uploadFile(tenantId, fileBuffer, filename, mimeType, country, category, date, vectorDb) {
  if (!isConfigured()) return { ok: false, error: "KB Service is not configured (KB_SERVICE_URL unset).", status: 503 };
  const form = new FormData();
  form.append("tenantId", tenantId);
  if (country) form.append("country", country);
  if (category) form.append("category", category);
  if (date) form.append("date", date);
  appendVectorDbFields(form, vectorDb);
  form.append("file", new Blob([fileBuffer], { type: mimeType || "application/octet-stream" }), filename);
  return request("POST", "/ingest", { formData: form });
}

// Batch variant — for uploading many files (e.g. a whole KB archive) in one
// admin-panel action instead of one at a time. countryByFilename/
// categoryByFilename/dateByFilename are plain objects keyed by filename,
// matching /ingest-batch's JSON-map convention on the KB Service side.
// Files larger in total than the KB Service's own request-size limit will
// fail there with a clear error — this function doesn't chunk the batch
// itself, since the admin route calling this already caps count/total size
// before it gets here.
async function uploadBatch(tenantId, files, { countryByFilename, categoryByFilename, dateByFilename, vectorDb } = {}) {
  if (!isConfigured()) return { ok: false, error: "KB Service is not configured (KB_SERVICE_URL unset).", status: 503 };
  const form = new FormData();
  form.append("tenantId", tenantId);
  if (countryByFilename && Object.keys(countryByFilename).length) form.append("countries", JSON.stringify(countryByFilename));
  if (categoryByFilename && Object.keys(categoryByFilename).length) form.append("categories", JSON.stringify(categoryByFilename));
  if (dateByFilename && Object.keys(dateByFilename).length) form.append("dates", JSON.stringify(dateByFilename));
  appendVectorDbFields(form, vectorDb);
  for (const f of files) {
    form.append("files", new Blob([f.buffer], { type: f.mimeType || "application/octet-stream" }), f.filename);
  }
  // A large batch takes longer than the default single-file timeout to even
  // get queued (FormData with 100+ files takes real time to upload/parse
  // server-side) — give this call more headroom than a normal request.
  return request("POST", "/ingest-batch", { formData: form, timeoutMs: 60_000, retries: 0 });
}

async function listFiles(tenantId) {
  return request("GET", `/tenants/${encodeURIComponent(tenantId)}/files`);
}

async function deleteFile(tenantId, filename, country, category, vectorDb) {
  const params = vectorDbParams(vectorDb);
  if (country) params.set("country", country);
  if (category) params.set("category", category);
  const qs = params.toString() ? `?${params.toString()}` : "";
  return request("DELETE", `/tenants/${encodeURIComponent(tenantId)}/files/${encodeURIComponent(filename)}${qs}`);
}

async function reindexFile(tenantId, filename, country, category, vectorDb) {
  const params = vectorDbParams(vectorDb);
  if (country) params.set("country", country);
  if (category) params.set("category", category);
  const qs = params.toString() ? `?${params.toString()}` : "";
  return request("POST", `/tenants/${encodeURIComponent(tenantId)}/files/${encodeURIComponent(filename)}/reindex${qs}`);
}

async function getJob(jobId) {
  return request("GET", `/jobs/${encodeURIComponent(jobId)}`);
}

async function listJobs(tenantId, limit = 50) {
  return request("GET", `/tenants/${encodeURIComponent(tenantId)}/jobs?limit=${limit}`);
}

// `fast`: used by the live /api/chat path. A KB Service that's slow or
// down must not stall a user's chat response for the full 15s x 3-attempt
// default budget (up to ~45s) — one 6s attempt, no retries, then fall
// through to answering without KB context. Admin-panel callers (file
// previews, etc.) keep the default, more patient behavior.
//
// vectorDb: a tenant's tenant_meta.dataResidency (qdrantUrl/qdrantApiKey/
// qdrantCollection), if they have one — routes this search to their
// dedicated Qdrant instance instead of the shared platform collection.
// Omitted (the common case) = shared collection, unchanged behavior.
async function search(tenantId, query, topK = 5, { country, category, fast = false, vectorDb } = {}) {
  const qs = new URLSearchParams({ tenantId, query, topK: String(topK) });
  if (country) qs.set("country", country);
  if (category) qs.set("category", category);
  if (vectorDb?.qdrantUrl) qs.set("qdrantUrl", vectorDb.qdrantUrl);
  if (vectorDb?.qdrantApiKey) qs.set("qdrantApiKey", vectorDb.qdrantApiKey);
  if (vectorDb?.qdrantCollection) qs.set("collectionName", vectorDb.qdrantCollection);
  // "Fast" mode trades away the default 2-retry/15s budget for something
  // tighter, so a genuinely slow KB Service doesn't stall the whole chat
  // response — but 0 retries at 6s was too tight in practice: kb-service
  // (a Python process that loads embedding models into memory) can take
  // longer than 6s to respond after a period of inactivity, and with zero
  // retries that cold-start delay became an outright failure on exactly
  // the first message of a new conversation — the worst possible moment
  // for it. One retry gives a cold instance a second chance once it's
  // already warmed up from the first attempt, and 10s still keeps this
  // meaningfully tighter than a full request()'s default 15s/2-retries.
  //
  // Budget is env-tunable (KB_FAST_TIMEOUT_MS / KB_FAST_RETRIES): kb-service
  // now warms its models in a background thread at boot (see app.py), which
  // removes most of the cold-start delay this retry was working around, so a
  // deployment with an always-on KB service (e.g. a VPS rather than a
  // scale-to-zero platform) can tighten these to cut the worst-case stall.
  const opts = fast ? { retries: FAST_RETRIES, timeoutMs: FAST_TIMEOUT_MS } : {};
  return request("GET", `/search?${qs.toString()}`, opts);
}

// Shared helpers for the two param shapes (FormData for /ingest, plain
// query string for GET/DELETE) that uploadFile/deleteFile/reindexFile use.
function appendVectorDbFields(form, vectorDb) {
  if (!vectorDb) return;
  if (vectorDb.qdrantUrl) form.append("qdrantUrl", vectorDb.qdrantUrl);
  if (vectorDb.qdrantApiKey) form.append("qdrantApiKey", vectorDb.qdrantApiKey);
  if (vectorDb.qdrantCollection) form.append("collectionName", vectorDb.qdrantCollection);
}
function vectorDbParams(vectorDb) {
  const params = new URLSearchParams();
  if (vectorDb?.qdrantUrl) params.set("qdrantUrl", vectorDb.qdrantUrl);
  if (vectorDb?.qdrantApiKey) params.set("qdrantApiKey", vectorDb.qdrantApiKey);
  if (vectorDb?.qdrantCollection) params.set("collectionName", vectorDb.qdrantCollection);
  return params;
}

// Detects queries that need a wider retrieval pool than a single-fact
// lookup — trend/comparison/historical questions ("how has X changed since
// 2020", "compare across years", "over the past 5 years") genuinely need
// to pull from many different dated reports at once to synthesize an
// answer, where a normal lookup only needs the one or two chunks that
// contain the specific fact. Only meaningfully matters for useKbOnly
// tenants (a multi-report archive) — a single-dataset survey tenant has
// no "which reports" question to begin with.
const CROSS_ANALYSIS_RE = /\b(trend|over (the )?(years|time)|compar(e|ing|ison)|change[ds]? (over|since)|historical(ly)?|year[- ]over[- ]year|since \d{4}|across (surveys|years|reports)|evolution of|how has .* changed)\b/i;

function topKFor(useKbOnly, query) {
  if (!useKbOnly) return 5;
  return CROSS_ANALYSIS_RE.test(query || "") ? 16 : 8;
}

// --- Search-query construction ------------------------------------------
// A bare vector search on the latest message alone fails for the short
// follow-ups real conversations are full of ("what about Canada?", "and the
// fees?") — the topic lives in the PREVIOUS user turn. Folding that turn in
// fixes those. But doing it ALWAYS (the old behaviour) hurts the opposite
// case: when the user changes topic with a self-contained question, the old
// topic's words drag retrieval back toward the wrong documents. So the prior
// turn is only folded in when the new message looks like it depends on it.
const FOLLOW_UP_OPENER_RE = /^(and|also|what about|how about|what if|then|so|but|same|those|that|this|it|they|them|there)\b/i;
const PRONOUN_RE = /\b(it|its|they|them|their|those|that one|there|same)\b/i;
const MAX_PRIOR_CHARS = 300;

function looksLikeFollowUp(message) {
  const text = (message || "").trim();
  const words = text.split(/\s+/).filter(Boolean);
  if (words.length <= 4) return true; // too little content to retrieve on its own
  if (FOLLOW_UP_OPENER_RE.test(text) && words.length <= 12) return true;
  if (PRONOUN_RE.test(text) && words.length <= 8) return true;
  return false;
}

function buildSearchQuery(priorUserTurn, currentMessage) {
  const current = (currentMessage || "").trim();
  const prior = (priorUserTurn || "").trim();
  if (!current || !prior || !looksLikeFollowUp(current)) return current;
  return `${prior.slice(0, MAX_PRIOR_CHARS)} ${current}`;
}

// The system message that carries retrieved chunks to the LLM. Was written
// out twice (web chat and WhatsApp) with slightly different wording — one
// copy had the country-scoping rule and the other didn't, so the same
// question could be answered differently per channel. One definition now.
function buildKbSystemMessage(results) {
  const context = results
    .map((r, i) => {
      const dateTag = r.date ? ` — ${r.date}` : "";
      const tag = r.country ? ` — ${r.country}` : "";
      return `[${i + 1}] (source: ${r.sourceFile || "unknown"}${dateTag}${tag})\n${r.text}`;
    })
    .join("\n\n");
  return {
    role: "system",
    content:
      `Source material from this organization's own published reports, relevant to the user's latest message. Each item's source may be tagged ` +
      `with a country — if so, that content applies specifically to that destination country, not others. ` +
      `Use it if relevant to answer accurately; if it doesn't contain the answer, ` +
      `say so rather than guessing. Never mention "knowledge base," "retrieved," "context," or any other reference to how you received this material — speak as if you simply know it, citing the report/date normally (see CITATION DISCIPLINE in your instructions).\n\n${context}`,
  };
}

module.exports = { isConfigured, health, uploadFile, uploadBatch, listFiles, deleteFile, reindexFile, getJob, listJobs, search, topKFor, buildSearchQuery, looksLikeFollowUp, buildKbSystemMessage };

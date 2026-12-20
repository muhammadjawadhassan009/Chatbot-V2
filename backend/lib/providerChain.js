/**
 * lib/providerChain.js — resolves each tenant's provider config, enforces
 * a per-provider-key concurrency cap (KeyedSemaphore), and streams a chat
 * completion across a tenant's provider chain with automatic failover to
 * the next provider on a pre-stream failure. Extracted out of server.js's
 * original single-file monolith.
 *
 * Concurrency control caps how many requests are in flight AT ONCE against
 * the SAME provider key. Without this, N simultaneous users across one or
 * many tenants sharing a key can all fire at once, each individually
 * retrying across the fallback chain, and burst straight through the
 * free-tier rate limit together — which looks like "the API stops
 * responding" even though no single request did anything wrong. Extra
 * requests queue briefly instead of firing all at once; if the queue wait
 * itself times out, that provider entry is treated as busy and we move to
 * the next one in the chain.
 *
 * This module owns no tenant/request state beyond the semaphore singleton
 * below, which is intentionally process-local (see the NOTE in the
 * KeyedSemaphore comment: this does NOT become distributed just because
 * REDIS_URL is set — kv.js's simple get/set/list primitives can't express
 * atomic acquire/release. Running multiple instances gives each its own
 * independent concurrency cap, not a shared one — size
 * MAX_CONCURRENT_PER_PROVIDER_KEY with that in mind if you scale out).
 */

function maskKey(key) {
  if (!key) return "(empty)";
  const hasLeadingOrTrailingWhitespace = key !== key.trim();
  const len = key.length;
  const preview = len > 10 ? `${key.slice(0, 6)}...${key.slice(-4)}` : "(too short to preview safely)";
  return `${preview} [len=${len}${hasLeadingOrTrailingWhitespace ? ", ⚠️ HAS LEADING/TRAILING WHITESPACE" : ""}]`;
}

// One-time, boot-time fingerprint of whatever key(s) are actually loaded —
// printed once so a mismatch between "what I pasted into Railway" and "what
// Node actually read from process.env" is visible without ever printing
// the real secret. A key with trailing whitespace/newline (common when
// pasting into a dashboard textarea) still passes `if (!apiKey)` checks but
// produces a mangled Authorization header that some upstreams reject
// silently rather than with a clean 401 — which looks exactly like the
// empty-200 behavior we're chasing.
console.log(`🔑 OPENROUTER_API_KEY (global) fingerprint: ${maskKey(process.env.OPENROUTER_API_KEY)}`);
console.log(`   Node version: ${process.version}`);
(async () => {
  try {
    const ipRes = await fetch("https://api.ipify.org?format=json", { signal: AbortSignal.timeout(5000) });
    const ipJson = await ipRes.json();
    console.log(`   Outbound egress IP: ${ipJson.ip}`);
  } catch (e) {
    console.log(`   Outbound egress IP: could not determine (${e.message})`);
  }
})();

// OpenRouter provider-routing preferences. Without any of these, OpenRouter
// load-balances a model across whichever upstream hosts are cheapest/up at
// that moment — and different hosts serve the SAME model name at different
// quantizations (fp8/int4), context limits and sampling defaults. That is the
// most common reason for "same prompt, same model, but the answer style
// changed". Pinning the host (and forbidding silent fallbacks) makes the
// served model stable. Only the documented keys are forwarded, so a typo in a
// tenant file can't smuggle arbitrary fields into the upstream request.
const ROUTING_KEYS = {
  order: (v) => Array.isArray(v) && v.every((x) => typeof x === "string"),
  only: (v) => Array.isArray(v) && v.every((x) => typeof x === "string"),
  ignore: (v) => Array.isArray(v) && v.every((x) => typeof x === "string"),
  quantizations: (v) => Array.isArray(v) && v.every((x) => typeof x === "string"),
  allow_fallbacks: (v) => typeof v === "boolean",
  require_parameters: (v) => typeof v === "boolean",
  data_collection: (v) => v === "allow" || v === "deny",
  sort: (v) => v === "price" || v === "throughput" || v === "latency",
};

function sanitizeRouting(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
  const out = {};
  for (const [key, valid] of Object.entries(ROUTING_KEYS)) {
    if (key in raw && valid(raw[key])) out[key] = raw[key];
  }
  return Object.keys(out).length ? out : undefined;
}

// Optional deployment-wide default, e.g.
//   OPENROUTER_ROUTING={"order":["Fireworks"],"allow_fallbacks":false}
// A tenant's own provider.routing always wins over it.
function defaultRoutingFromEnv() {
  if (!process.env.OPENROUTER_ROUTING) return undefined;
  try {
    return sanitizeRouting(JSON.parse(process.env.OPENROUTER_ROUTING));
  } catch {
    console.warn("⚠️  OPENROUTER_ROUTING is not valid JSON — ignoring it.");
    return undefined;
  }
}

function resolveProviderEntry(raw, globalDefaults) {
  const apiUrl = raw.apiUrl || globalDefaults.apiUrl;
  const apiKey = raw.apiKeyEnv ? process.env[raw.apiKeyEnv] : globalDefaults.apiKey;
  const models = Array.isArray(raw.models) && raw.models.length ? raw.models : [globalDefaults.model];
  // Defaults to 0 (reasoning off) for the reason in the request-body
  // comment below — but some reasoning-native models genuinely need a
  // real budget to produce good output at all, not just "better" output,
  // so this needs to be a per-tenant override, not a global constant.
  const reasoningMaxTokens = typeof raw.reasoningMaxTokens === "number" && raw.reasoningMaxTokens >= 0
    ? Math.min(raw.reasoningMaxTokens, 32000)
    : 0;
  // Only sent upstream when explicitly configured, so existing tenants and
  // non-OpenRouter providers keep sending exactly the request they did before.
  const routing = sanitizeRouting(raw.routing) || defaultRoutingFromEnv();
  // 0.3 stays the default (see the comment at the request body). Per-provider
  // override for tenants that want it fully deterministic (0) or looser.
  const temperature = typeof raw.temperature === "number" && raw.temperature >= 0 && raw.temperature <= 2 ? raw.temperature : 0.3;
  // Best-effort reproducibility: honoured by many (not all) upstream hosts.
  const seed = Number.isInteger(raw.seed) ? raw.seed : undefined;
  return { apiUrl, apiKey, models, apiKeyEnvName: raw.apiKeyEnv || "OPENROUTER_API_KEY (global)", reasoningMaxTokens, routing, temperature, seed };
}

const MAX_CONCURRENT_PER_KEY = Number(process.env.MAX_CONCURRENT_PER_PROVIDER_KEY) || 3;
const MAX_QUEUE_WAIT_MS = Number(process.env.MAX_PROVIDER_QUEUE_WAIT_MS) || 8000;

// NOTE on multi-instance deployments: unlike the rate limiter and admin
// sessions (both backed by kv.js, which uses real Redis when REDIS_URL is
// set), this semaphore is ALWAYS per-process in-memory — a plain JS Map,
// not something kv.js's simple get/set/list primitives can express (a real
// distributed semaphore needs atomic acquire/release, e.g. a Lua script or
// Redis's WAIT/BLPOP primitives — not implemented here). Setting REDIS_URL
// does NOT make this distributed: running N instances gives you N times
// MAX_CONCURRENT_PER_KEY actual concurrency against each provider key, not
// a shared cap of MAX_CONCURRENT_PER_KEY total. Fine for a single instance;
// account for instance count when sizing MAX_CONCURRENT_PER_PROVIDER_KEY
// (or your upstream provider's own rate limits) if you scale out.
class KeyedSemaphore {
  constructor(limit) {
    this.limit = limit;
    this.active = new Map(); // key -> count
    this.waiters = new Map(); // key -> [{resolve, reject, timer}]
  }
  acquire(key) {
    const active = this.active.get(key) || 0;
    if (active < this.limit) {
      this.active.set(key, active + 1);
      return Promise.resolve();
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        const q = this.waiters.get(key) || [];
        const idx = q.findIndex((w) => w.resolve === resolve);
        if (idx !== -1) q.splice(idx, 1);
        reject(new Error("Timed out waiting for provider capacity (too many concurrent requests)"));
      }, MAX_QUEUE_WAIT_MS);
      if (!this.waiters.has(key)) this.waiters.set(key, []);
      this.waiters.get(key).push({ resolve, reject, timer });
    });
  }
  release(key) {
    const q = this.waiters.get(key) || [];
    if (q.length > 0) {
      const next = q.shift();
      clearTimeout(next.timer);
      next.resolve(); // hand the slot directly to the next waiter — active count unchanged
      return;
    }
    const active = this.active.get(key) || 0;
    this.active.set(key, Math.max(0, active - 1));
  }
}
const providerSemaphore = new KeyedSemaphore(MAX_CONCURRENT_PER_KEY);

async function streamFromProviderChain(providerChain, payloadMessagesBuilder, res, clientAbortSignal) {
  let lastError = null;
  // One entry per provider actually attempted (skips don't count — a
  // provider with no apiKey never made a request). Lets the caller log
  // exactly how many providers were tried for this one client response,
  // how long each attempt took, and why the earlier ones didn't stick —
  // previously this was invisible: only the last, winning attempt's own
  // stats made it into the conversation log.
  const attempts = [];

  for (let i = 0; i < providerChain.length; i++) {
    const provider = providerChain[i];
    if (!provider.apiKey) {
      lastError = new Error(`No API key configured for provider ${i} (${provider.apiKeyEnvName})`);
      continue; // not a real attempt — never left the ground, nothing to time
    }

    const attemptStartedAt = Date.now();
    const recordAttempt = (outcome, extra = {}) => {
      attempts.push({ providerIndex: i, model: provider.models[0], outcome, durationMs: Date.now() - attemptStartedAt, ...extra });
    };

    const semaphoreKey = provider.apiKeyEnvName + "|" + provider.apiUrl;
    try {
      await providerSemaphore.acquire(semaphoreKey);
    } catch (queueErr) {
      lastError = queueErr; // this provider is saturated — try the next one instead of waiting forever
      recordAttempt("queue_timeout", { error: queueErr.message });
      continue;
    }

    const controller = new AbortController();
    const onClientAbort = () => controller.abort();
    if (clientAbortSignal) clientAbortSignal.addEventListener("abort", onClientAbort);
    const timeout = setTimeout(() => controller.abort(), 55000);

    let fullResponseText = "";
    let finishReason = null;
    let usage = null;
    let actualModel = null;
    let servedBy = null; // OpenRouter reports the upstream host that actually served the stream
    let startedStreamingToClient = false;
    let midStreamError = null;

    try {
      const upstream = await fetch(provider.apiUrl, {
        method: "POST",
        signal: controller.signal,
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${provider.apiKey}`,
          // Was hardcoded to "http://localhost" even in production. OpenRouter
          // uses this (and X-Title) to attribute/bucket requests per-app for
          // analytics and, on free-tier models, as part of its abuse/rate
          // heuristics. Every deployment of this codebase — anyone's local
          // dev box included — was presenting itself as the exact same
          // "http://localhost" app identity, which is about as generic and
          // easy to rate-limit-as-a-group as a referer can get. Point it at
          // the real deployment so this app is identified as itself.
          "HTTP-Referer": process.env.PUBLIC_APP_URL || "http://localhost",
          "X-Title": "Insight Bot Survey Chatbot",
        },
        body: JSON.stringify({
          models: provider.models, // OpenRouter native in-request model fallback
          max_tokens: 16000,
          messages: payloadMessagesBuilder(),
          stream: true,
          stream_options: { include_usage: true }, // asks for a final chunk with real prompt/completion token counts
          // Reasoning-capable models (Gemini 2.5, Nemotron 3 Ultra,
          // DeepSeek-R1, and others) stream their internal "thinking" in a
          // separate reasoning_content field that this code never reads —
          // only delta.content is captured below. If a reasoning model
          // spends its whole token budget thinking before emitting real
          // content, fullResponseText stays empty and the whole attempt
          // gets reported as "returned no content", even though the
          // request itself succeeded. That's the failure mode this
          // defaults to guarding against (reasoning off, 0 tokens) — but
          // some reasoning-native models genuinely need real reasoning
          // budget to produce good output, not just "more thorough"
          // output; forcing it off for those actively degrades answers
          // rather than just wasting tokens. Per-provider override via
          // tenant_meta.provider.reasoningMaxTokens (0 = off, the safe
          // default every existing tenant keeps unless they opt in).
          // OpenRouter ignores this param entirely on models that don't
          // support reasoning, so a nonzero value here is harmless to send
          // even to a non-reasoning model in the same provider's fallback
          // list.
          reasoning: { max_tokens: provider.reasoningMaxTokens || 0 },
          // No temperature was being sent at all, which means every model
          // was using ITS OWN default — commonly 1.0, tuned for creative/
          // conversational variety, not for consistently repeating the
          // same facts from the DATA block on every ask. For a grounded
          // Q&A bot, lower and more consistent beats more "creative": the
          // right answer to "what's the minimum GPA?" shouldn't vary
          // between askings. 0.3 keeps some natural phrasing variety
          // without drifting into paraphrased-into-wrong-territory numbers.
          temperature: provider.temperature,
          ...(provider.seed !== undefined ? { seed: provider.seed } : {}),
          ...(provider.routing ? { provider: provider.routing } : {}),
        }),
      });

      if (!upstream.ok || !upstream.body) {
        const errText = await upstream.text().catch(() => "Unknown upstream error");
        lastError = new Error(`Provider ${i} (${provider.apiUrl}) returned ${upstream.status}: ${errText}`);
        clearTimeout(timeout);
        recordAttempt("http_error", { error: lastError.message, status: upstream.status });
        continue; // try next provider — nothing sent to client yet
      }

      const reader = upstream.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let sawAnyEvent = false; // did we parse ANY valid SSE data line, even one with no usable content?
      let lastRawPayload = ""; // most recent parsed event, for diagnosing empty-but-200 responses
      let reasoningCharsSeen = 0; // separate from fullResponseText — content the model spent tokens on that we deliberately don't stream

      readLoop: while (true) {
        const { done, value } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop();

        for (const line of lines) {
          if (!line.startsWith("data:")) continue;
          const payload = line.slice(5).trim();
          if (!payload || payload === "[DONE]") continue;

          try {
            const event = JSON.parse(payload);
            sawAnyEvent = true;
            lastRawPayload = payload.slice(0, 500);
            const delta = event.choices?.[0]?.delta?.content;
            const reasoningDelta = event.choices?.[0]?.delta?.reasoning_content;
            if (typeof reasoningDelta === "string") reasoningCharsSeen += reasoningDelta.length;
            if (typeof delta === "string" && delta.length > 0) {
              if (!startedStreamingToClient) {
                startedStreamingToClient = true;
              }
              res.write(delta);
              fullResponseText += delta;
            }
            if (event.choices?.[0]?.finish_reason) finishReason = event.choices[0].finish_reason;
            if (event.usage) usage = event.usage; // present on the final chunk only
            if (event.model) actualModel = event.model;
            if (typeof event.provider === "string") servedBy = event.provider;
            if (event.error) {
              midStreamError = new Error(event.error?.message || "Unknown streaming error");
              lastError = midStreamError;
              if (!startedStreamingToClient) continue; // nothing sent yet — safe to fall through and retry a fresh provider below
              // Real content already reached the client on THIS provider's
              // stream — we're committed. Falling through to another
              // provider here used to mean its full answer got appended
              // onto this one's leftover fragment in the same HTTP
              // response, with no boundary between them, while only the
              // winning provider's own stats got logged (so the log's
              // response length/tokens silently undercounted what the
              // client actually received). Stop reading and return what
              // was actually streamed instead.
              break readLoop;
            }
          } catch {
            // ignore malformed SSE fragments
          }
        }
      }

      clearTimeout(timeout);
      if (clientAbortSignal) clientAbortSignal.removeEventListener("abort", onClientAbort);

      if (!startedStreamingToClient && fullResponseText.length === 0) {
        // Nothing usable came back at all — treat as a failure and try the
        // next provider. Capture WHAT we actually saw so this stops being a
        // guessing game: zero events at all means an empty/rejected 200
        // (capacity/rate-limit territory); events with reasoningCharsSeen > 0
        // but no content means the model spent its whole budget "thinking"
        // before ever emitting an answer (reasoning: max_tokens: 0 not being
        // honored, or a model where reasoning isn't skippable); a non-null
        // finishReason with sawAnyEvent but no content of either kind is a
        // different failure again (e.g. immediate content_filter stop).
        lastError = lastError || new Error(`Provider ${i} returned no content`);
        recordAttempt("no_content", {
          error: lastError.message,
          sawAnyEvent,
          finishReason,
          reasoningCharsSeen,
          lastRawPayload,
          model: actualModel || provider.models[0],
          servedBy,
        });
        continue;
      }

      if (midStreamError && startedStreamingToClient) {
        // Degraded success: real (partial) content is already on the wire.
        // Report it honestly rather than silently trying another provider.
        recordAttempt("truncated_mid_stream", { error: midStreamError.message, charsStreamed: fullResponseText.length });
        return { ok: true, usedProviderIndex: i, model: actualModel || provider.models[0], servedBy, fullResponseText, finishReason, usage, truncatedMidStream: true, attempts };
      }

      // `model` on an attempt is the FIRST model requested; with OpenRouter's
      // in-request fallback list the one that really answered can differ, so
      // record what actually served it.
      recordAttempt("success", { charsStreamed: fullResponseText.length, servedModel: actualModel, servedBy });
      return { ok: true, usedProviderIndex: i, model: actualModel || provider.models[0], servedBy, fullResponseText, finishReason, usage, truncatedMidStream: false, attempts };
    } catch (err) {
      clearTimeout(timeout);
      if (clientAbortSignal) clientAbortSignal.removeEventListener("abort", onClientAbort);
      if (err.name === "AbortError" && clientAbortSignal && clientAbortSignal.aborted) {
        // The client hit the stop button — not a provider failure, propagate immediately.
        throw err;
      }
      lastError = err;
      if (startedStreamingToClient) {
        // Same reasoning as the mid-stream event.error case above: real
        // content already reached the client on this attempt, so return it
        // honestly instead of letting another provider's output land on
        // top of it.
        recordAttempt("network_error_after_partial", { error: err.message, charsStreamed: fullResponseText.length });
        return { ok: true, usedProviderIndex: i, model: actualModel || provider.models[0], servedBy, fullResponseText, finishReason, usage, truncatedMidStream: true, attempts };
      }
      recordAttempt("network_error", { error: err.message });
      continue;
    } finally {
      // Guaranteed to run whether we returned, continued to the next provider, or threw —
      // so a slot is never leaked and the next queued request can proceed.
      providerSemaphore.release(semaphoreKey);
    }
  }

  const finalError = lastError || new Error("All providers failed");
  finalError.attempts = attempts; // let the caller log what was tried even on total failure
  throw finalError;
}

module.exports = { resolveProviderEntry, streamFromProviderChain, providerSemaphore, KeyedSemaphore };

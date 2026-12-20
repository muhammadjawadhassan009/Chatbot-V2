const test = require("node:test");
const assert = require("node:assert/strict");
const { buildSearchQuery, looksLikeFollowUp, buildKbSystemMessage, topKFor } = require("../lib/kbClient");

test("buildSearchQuery: first message is searched as-is", () => {
  assert.equal(buildSearchQuery(undefined, "What is the minimum GPA for a Master's?"), "What is the minimum GPA for a Master's?");
});

test("buildSearchQuery: short follow-ups get the previous question folded in", () => {
  assert.equal(buildSearchQuery("UK student visa fees", "what about Canada?"), "UK student visa fees what about Canada?");
  assert.equal(buildSearchQuery("UK student visa fees", "and the deadline?"), "UK student visa fees and the deadline?");
  assert.equal(buildSearchQuery("Canada study permit", "how much is it"), "Canada study permit how much is it");
});

test("buildSearchQuery: a self-contained new question is NOT polluted by the previous topic", () => {
  const q = "Which scholarships are available for Pakistani students applying to Germany?";
  assert.equal(buildSearchQuery("UK student visa fees", q), q);
  assert.equal(buildSearchQuery("UK visa fees", "How much is the visa fee for Canada?"), "How much is the visa fee for Canada?");
});

test("buildSearchQuery: long prior turns are capped", () => {
  const prior = "x".repeat(1000);
  const out = buildSearchQuery(prior, "and why?");
  assert.ok(out.length < 320, `got ${out.length}`);
  assert.ok(out.endsWith("and why?"));
});

test("buildSearchQuery: tolerates null/empty input", () => {
  assert.equal(buildSearchQuery(null, "  hello there friend ok yes  "), "hello there friend ok yes");
  assert.equal(buildSearchQuery("prior", ""), "");
});

test("looksLikeFollowUp heuristics", () => {
  assert.equal(looksLikeFollowUp("fees?"), true);
  assert.equal(looksLikeFollowUp("does it include accommodation costs here"), true); // pronoun + short
  assert.equal(looksLikeFollowUp("Explain the full process for applying to a PhD in Australia with funding"), false);
});

test("buildKbSystemMessage: numbers sources, tags date/country, carries grounding rules", () => {
  const msg = buildKbSystemMessage([
    { sourceFile: "uk.md", date: "2024-01-01", country: "United Kingdom", text: "Fees are 20,000." },
    { text: "Orphan chunk" },
  ]);
  assert.equal(msg.role, "system");
  assert.match(msg.content, /\[1\] \(source: uk\.md — 2024-01-01 — United Kingdom\)\nFees are 20,000\./);
  assert.match(msg.content, /\[2\] \(source: unknown\)\nOrphan chunk/);
  assert.match(msg.content, /say so rather than guessing/);
  assert.match(msg.content, /applies specifically to that destination country/);
});

test("topKFor unchanged: 5 normally, wider for KB-only trend questions", () => {
  assert.equal(topKFor(false, "anything"), 5);
  assert.equal(topKFor(true, "fees"), 8);
  assert.equal(topKFor(true, "how has it changed since 2020"), 16);
});

"use strict";
// ============================================================
// Diagnostic Recall Logger (recall_log.js)
//
// Records per-turn recall metadata (IDs, titles, scores, dedup drops)
// as daily JSONL files without persisting full card prose.
// Fail-silent: errors never interrupt chat requests.
// ============================================================

const fs = require("fs");
const path = require("path");

const MAX_TEXT = 300;
let logDir = process.env.VERDIGRIS_RECALL_LOG_DIR || path.join(__dirname, "recall_log");

function configure(dir) {
  if (dir) logDir = dir;
}

function _shiftUtc8(d) {
  return new Date(d.getTime() + 8 * 3600 * 1000);
}

function _day(d) {
  return _shiftUtc8(d).toISOString().slice(0, 10);
}

function _ts(d) {
  return _shiftUtc8(d).toISOString().replace("T", " ").slice(0, 19);
}

function _short(s, n) {
  const str = String(s == null ? "" : s);
  return str.length > n ? str.slice(0, n) + "…" : str;
}

function _idOf(c) {
  return (c && (c.id || c.bucket_id)) || "";
}

function _cardMini(c) {
  return {
    id: _idOf(c),
    name: _short(c.name || c.title, 40),
    score: typeof c.score === "number" ? Number(c.score.toFixed(4)) : null,
  };
}

function _ids(arr) {
  return (arr || []).map(_idOf).filter(Boolean);
}

function record(p) {
  try {
    if (process.env.VERDIGRIS_RECALL_LOG === "0") return;
    const payload = p || {};
    const now = new Date();
    const retrieved = payload.retrieved || [];
    const finalCards = payload.finalCards || [];

    if (!payload.route && !payload.query && !retrieved.length && !finalCards.length) return;

    const retrievedIds = _ids(retrieved);
    const finalIds = _ids(finalCards);
    const droppedByDedup = retrievedIds.filter((id) => finalIds.indexOf(id) < 0);

    const rec = {
      ts: _ts(now),
      ts_utc: now.toISOString(),
      route: payload.route || "",
      query: _short(payload.query, MAX_TEXT),
      keywords: payload.keywords || [],
      recall_mode: !!payload.recallMode,
      recall_outcome: payload.outcome || null,
      n_retrieved: retrieved.length,
      n_injected: finalCards.length,
      retrieved: retrieved.map((e) => ({
        id: _idOf(e),
        name: _short(e.title || e.name, 40),
        level: e.inject_level || "",
        reason: _short(e.reason, 30),
      })),
      injected: finalCards.map(_cardMini),
      dropped_by_dedup: droppedByDedup,
    };

    if (payload.pool && payload.pool.length) {
      rec.pool = payload.pool;
      rec.pool_total = payload.poolTotal;
      rec.min_score = payload.minScore;
    }

    if (!fs.existsSync(logDir)) fs.mkdirSync(logDir, { recursive: true });
    fs.appendFileSync(path.join(logDir, _day(now) + ".jsonl"), JSON.stringify(rec) + "\n", "utf8");
  } catch (e) {
    console.error("[recall_log] skip:", e.message);
  }
}

module.exports = { configure, record };

"use strict";
// ============================================================
// Verdigris Inline Memory Protocols (card_tags.js)
//
// Write protocol (appended by assistant inside normal response):
//     [记住:浮现|tag1,tag2]content[/记住]      (allow_resurface = true)
//     [记住:不浮现|共识]content[/记住]         (allow_resurface = false)
//     [记住|tag1,tag2]content[/记住]           (default allow_resurface)
//     [记住]content[/记住]                     (auto-tagged by engine)
//
// Gateway intercepts tags at stream tail, posts to engine /api/hold,
// and appends receipt tags for clients to render:
//     [记住结果:ok|新建→标题 分类]
//     [记住结果:err|错误：xxx]
//
// Expand protocol (stateless storyline pagination):
//     [展开:group_id]
//
// Set CARD_TAGS=0 to disable inline write interception without code edits.
// Fail-silent by design: never interrupts normal chat streaming.
// ============================================================

const axios = require("axios");

const TAG_RE = /\[记住(?::([^\]\n]{0,120}))?\]([\s\S]*?)\[\/记住\]/g;
const MAX_PER_TURN = 2;
const MIN_CONTENT_LEN = 30;
const THINKING_RE = /<thinking>[\s\S]*?<\/thinking>/gi;
const CODE_SPAN_RE = /```[\s\S]*?```|`[^`\n]*`/g;
const RESULT_PREFIX = "[记住结果:";
const EXPAND_TAG_RE = /\[展开\s*[:：]\s*([^\]\n]{1,40})\]/g;

function stripNonBody(text) {
  return String(text || "").replace(THINKING_RE, "").replace(CODE_SPAN_RE, "");
}

function parseTags(text, maxPerTurn) {
  if (typeof text !== "string" || !text) return [];
  const limit = Number(maxPerTurn) > 0 ? Number(maxPerTurn) : MAX_PER_TURN;
  const items = [];
  TAG_RE.lastIndex = 0;
  let m;
  while ((m = TAG_RE.exec(text)) !== null) {
    if (items.length >= limit) break;
    const head = (m[1] || "").trim();
    const content = (m[2] || "").trim();
    let tags = "";
    let allowResurface;
    if (head) {
      const parts = head.split("|");
      const flag = parts[0].trim();
      if (flag === "浮现" || flag === "允许浮现") allowResurface = true;
      else if (flag === "不浮现" || flag === "禁止浮现") allowResurface = false;
      if (parts[1]) tags = parts[1].trim();
    }
    items.push({ tags, content, allowResurface });
  }
  return items;
}

function clean(text) {
  return String(text || "").replace(/[\[\]]/g, " ").replace(/\r?\n/g, " ").trim().slice(0, 80);
}

async function saveOne(item, cfg) {
  if (!item.content) return "err|错误：记忆内容是空的";
  if (item.content.length < MIN_CONTENT_LEN) {
    return "err|错误：标签内容太短（不到 " + MIN_CONTENT_LEN + " 字），未保存";
  }
  try {
    const payload = { content: item.content, tags: item.tags };
    if (item.allowResurface !== undefined) payload.allow_resurface = item.allowResurface;
    const engineUrl = (cfg.engineUrl || cfg.obUrl || "http://127.0.0.1:8000").replace(/\/$/, "");
    const resp = await axios.post(engineUrl + "/api/hold", payload, {
      timeout: cfg.timeout || 20000,
      maxRedirects: 0,
    });
    const data = resp.data || {};
    if (data.error) return "err|错误：" + clean(data.error);
    return "ok|" + clean(data.result || "已保存");
  } catch (e) {
    const msg = (e.response && e.response.data && e.response.data.error) || e.message || "保存失败";
    return "err|错误：" + clean(msg);
  }
}

async function processText(text, cfg) {
  if (process.env.CARD_TAGS === "0") return "";
  const options = cfg || {};
  const items = parseTags(stripNonBody(text), options.maxPerTurn);
  if (!items.length) return "";
  let results;
  try {
    results = await Promise.all(items.map((item) => saveOne(item, options)));
  } catch (e) {
    results = items.map(() => "err|错误：" + clean(e && e.message));
  }
  return "\n\n" + results.map((r) => RESULT_PREFIX + r + "]").join("");
}

function messageText(m) {
  if (!m) return "";
  const c = m.content;
  if (typeof c === "string") return c;
  if (Array.isArray(c)) {
    const out = [];
    for (let i = 0; i < c.length; i++) {
      const b = c[i];
      if (typeof b === "string") out.push(b);
      else if (b && typeof b.text === "string") out.push(b.text);
    }
    return out.join("\n");
  }
  return "";
}

function findExpandRequest(messages) {
  try {
    if (!Array.isArray(messages) || messages.length < 2) return null;
    let lastUser = -1;
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i] && messages[i].role === "user") {
        lastUser = i;
        break;
      }
    }
    if (lastUser <= 0) return null;
    let k = lastUser - 1;
    while (k >= 0 && messages[k] && messages[k].role === "system") k--;
    if (k < 0) return null;
    const prev = messages[k];
    if (!prev || prev.role !== "assistant") return null;
    const text = messageText(prev);
    if (!text || text.indexOf("[展开") < 0) return null;
    const re = new RegExp(EXPAND_TAG_RE.source, "g");
    let m = null;
    let last = null;
    while ((m = re.exec(text)) !== null) last = m;
    if (!last) return null;
    const group = String(last[1] || "").trim();
    if (!group) return null;

    let prior = 0;
    for (let j = 0; j < k; j++) {
      const mm = messages[j];
      if (!mm || mm.role !== "assistant") continue;
      const t = messageText(mm);
      if (!t || t.indexOf("[展开") < 0) continue;
      const re2 = new RegExp(EXPAND_TAG_RE.source, "g");
      let m2;
      while ((m2 = re2.exec(t)) !== null) {
        if (String(m2[1] || "").trim() === group) prior++;
      }
    }
    return { group, offset: prior * 3 };
  } catch (_) {
    return null;
  }
}

module.exports = {
  parseTags,
  processText,
  findExpandRequest,
  MAX_PER_TURN,
};

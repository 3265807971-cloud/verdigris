"use strict";
// ============================================================
// Verdigris Memory Gateway (server.js)
//
// Model-agnostic, cache-friendly LLM proxy gateway (0 local AI models).
// Sits between any OpenAI/Anthropic-compatible chat client and upstream
// LLM providers, orchestrating memory retrieval, context-presence dedup,
// volatile post-cache injection, and stream-tail [记住] interception.
// ============================================================

require("dotenv").config();
const express = require("express");
const axios = require("axios");
const cors = require("cors");
const fs = require("fs");
const path = require("path");
const { StringDecoder } = require("string_decoder");

const cardTags = require("./card_tags");
const clockTail = require("./clock_tail");
const recallLog = require("./recall_log");
const memory = require("./memory");

// --- Load config ---
const CONFIG_PATH =
  process.env.VERDIGRIS_GATEWAY_CONFIG ||
  path.join(__dirname, "gateway.config.json");

function loadConfig() {
  const defaults = {
    port: 3003,
    host: "127.0.0.1",
    engineBaseUrl: "http://127.0.0.1:8000",
    injectEnabled: true,
    maxInjectCards: 3,
    timeZone: "Asia/Shanghai",
    queryConstruction: {
      longMessageThresholdChars: 20,
      useLatestOnlyWhenLong: true,
      shortMessageConcatTurns: 3,
    },
    dedupMode: "context_presence",
    noEvidenceFallbackHint: true,
    injectFormat: {
      includeDate: true,
      includeTitleIfPresent: true,
    },
    inlineProtocols: {
      maxWritesPerTurn: 2,
    },
    defaultUpstreamBaseUrl: "",
    defaultUpstreamApiKeyEnv: "UPSTREAM_API_KEY",
    accessToken: "",
    providers: {},
  };

  let fileCfg = {};
  if (fs.existsSync(CONFIG_PATH)) {
    try {
      fileCfg = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8"));
    } catch (e) {
      console.error("[Gateway] Failed to parse config:", e.message);
    }
  }

  const cfg = {
    ...defaults,
    ...fileCfg,
    queryConstruction: { ...defaults.queryConstruction, ...(fileCfg.queryConstruction || {}) },
    injectFormat: { ...defaults.injectFormat, ...(fileCfg.injectFormat || {}) },
    inlineProtocols: { ...defaults.inlineProtocols, ...(fileCfg.inlineProtocols || {}) },
    providers: { ...(fileCfg.providers || {}) },
  };

  if (process.env.VERDIGRIS_GATEWAY_PORT) cfg.port = Number(process.env.VERDIGRIS_GATEWAY_PORT);
  if (process.env.VERDIGRIS_GATEWAY_HOST) cfg.host = process.env.VERDIGRIS_GATEWAY_HOST;
  if (process.env.VERDIGRIS_ENGINE_URL) cfg.engineBaseUrl = process.env.VERDIGRIS_ENGINE_URL;
  if (process.env.UPSTREAM_BASE_URL) cfg.defaultUpstreamBaseUrl = process.env.UPSTREAM_BASE_URL;
  if (process.env.GATEWAY_ACCESS_TOKEN) cfg.accessToken = process.env.GATEWAY_ACCESS_TOKEN;

  return cfg;
}

const config = loadConfig();
if (config.recallLogDir) recallLog.configure(config.recallLogDir);

const app = express();
app.use(cors());
app.use(express.json({ limit: "25mb" }));

// Optional access token middleware (localhost is always permitted when no token is configured)
app.use((req, res, next) => {
  if (req.path === "/health") return next();
  const token = config.accessToken;
  if (!token) return next();
  const auth = req.headers["authorization"] || req.headers["x-api-key"] || "";
  if (auth === token || auth === "Bearer " + token) return next();
  return res.status(403).json({ error: { message: "Forbidden: invalid gateway access token" } });
});

function resolveUpstream(providerName) {
  if (providerName && config.providers && config.providers[providerName]) {
    const p = config.providers[providerName];
    const baseUrl = String(p.baseUrl || "").replace(/\/$/, "");
    const envName = p.apiKeyEnv || "";
    const apiKey = (envName && process.env[envName]) || p.apiKey || "";
    return { baseUrl, apiKey, name: providerName };
  }
  const baseUrl = String(config.defaultUpstreamBaseUrl || "").replace(/\/$/, "");
  const apiKey = (config.defaultUpstreamApiKeyEnv && process.env[config.defaultUpstreamApiKeyEnv]) || "";
  return { baseUrl, apiKey, name: "default" };
}

function buildForwardHeaders(req, upstream) {
  const headers = { "Content-Type": "application/json" };
  if (req.headers["anthropic-version"]) headers["anthropic-version"] = req.headers["anthropic-version"];
  if (req.headers["anthropic-beta"]) headers["anthropic-beta"] = req.headers["anthropic-beta"];

  if (upstream.apiKey) {
    headers["Authorization"] = "Bearer " + upstream.apiKey;
    headers["x-api-key"] = upstream.apiKey;
  } else {
    if (req.headers["authorization"]) headers["Authorization"] = req.headers["authorization"];
    if (req.headers["x-api-key"]) headers["x-api-key"] = req.headers["x-api-key"];
  }
  return headers;
}

function stripSuffixV1(baseUrl) {
  return String(baseUrl || "").replace(/\/v1\/?$/, "").replace(/\/$/, "");
}

// =============================================================
// OpenAI-compatible: POST /v1/chat/completions
// =============================================================
async function handleOpenAIChatCompletions(req, res, upstream) {
  if (!upstream.baseUrl) {
    return res.status(500).json({
      error: { message: "No upstream baseUrl configured. Set UPSTREAM_BASE_URL or configure providers in gateway.config.json." },
    });
  }

  const body = { ...req.body };
  const messages = Array.isArray(body.messages) ? body.messages.map((m) => ({ ...m })) : [];

  const userMessage = memory.extractMultiTurnQuery(messages, config);
  const keywords = memory.extractKeywords(userMessage);
  const recallMode = memory.isRecallMode(userMessage);

  const memRes = await memory.retrieveMemories({
    config,
    configPath: CONFIG_PATH,
    queryTerms: keywords,
    rawUserMessage: userMessage,
    messages,
  });

  const finalCards = memory.filterRecentlyPushed(memRes.cards, messages);
  memory.markCardsPushed(finalCards);

  recallLog.record({
    route: "openai:" + upstream.name,
    query: userMessage,
    keywords,
    recallMode,
    retrieved: memRes.log,
    finalCards,
    outcome: memRes.outcome,
    pool: memRes.debug && memRes.debug.pool,
    poolTotal: memRes.debug && memRes.debug.candidate_total,
    minScore: memRes.debug && memRes.debug.min_score,
  });

  // Relocate volatile live clock block if present
  const liveClock = clockTail.takeCurrentTime({ messages }, false);

  // 1) Static prefix + temporal reference in system message (preserves prefix cache)
  const staticPrefix = memory.buildStaticSystemPrefix(config, CONFIG_PATH);
  const temporalLine = memory.buildTemporalLine(config.timeZone);
  const systemAddition = [staticPrefix, temporalLine].filter(Boolean).join("\n\n");

  if (systemAddition) {
    const sysIdx = messages.findIndex((m) => m.role === "system");
    if (sysIdx >= 0) {
      const existingSys = memory.extractTextFromContent(messages[sysIdx].content);
      messages[sysIdx] = { ...messages[sysIdx], content: existingSys + "\n\n" + systemAddition };
    } else {
      messages.unshift({ role: "system", content: systemAddition });
    }
  }

  // 2) Volatile recalled cards in the last user message (ephemeral per turn)
  const dynamicContext = memory.buildContextPrefix(finalCards, recallMode, config.injectFormat);
  if (dynamicContext) {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === "user") {
        let origText = "";
        let nonTextBlocks = [];
        if (typeof messages[i].content === "string") {
          origText = messages[i].content;
        } else if (Array.isArray(messages[i].content)) {
          origText = messages[i].content.filter((b) => b.type === "text").map((b) => b.text).join("\n");
          nonTextBlocks = messages[i].content.filter((b) => b.type !== "text");
        }
        let wrapped = memory.buildVolatileXml(dynamicContext);
        if (origText.trim()) {
          wrapped += "\n\n<current_user_message>\n" + origText + "\n</current_user_message>";
        }
        messages[i].content = nonTextBlocks.length > 0 ? [{ type: "text", text: wrapped }, ...nonTextBlocks] : wrapped;
        break;
      }
    }
  }

  if (liveClock) {
    clockTail.appendCurrentTime(messages, liveClock, false, true);
  }

  body.messages = messages;
  const targetUrl = stripSuffixV1(upstream.baseUrl) + "/v1/chat/completions";
  const headers = buildForwardHeaders(req, upstream);

  res.setHeader("X-Memory-Cards-Injected", String(finalCards.length));

  try {
    if (body.stream) {
      const upstreamResp = await axios.post(targetUrl, body, {
        headers,
        responseType: "stream",
        timeout: 180000,
      });

      res.setHeader("Content-Type", "text/event-stream");
      res.setHeader("Cache-Control", "no-cache");
      res.setHeader("Connection", "keep-alive");

      const decoder = new StringDecoder("utf8");
      let buf = "";
      let fullText = "";
      let lastId = "chatcmpl-verdigris";
      let lastModel = body.model || "";
      let finishing = false;

      function finishStream() {
        if (finishing) return;
        finishing = true;
        function endWith(extraText) {
          try {
            if (extraText) {
              res.write(
                "data: " +
                  JSON.stringify({
                    id: lastId,
                    object: "chat.completion.chunk",
                    created: Math.floor(Date.now() / 1000),
                    model: lastModel,
                    choices: [{ index: 0, delta: { content: extraText }, finish_reason: null }],
                  }) +
                  "\n\n"
              );
            }
          } catch (_) {}
          try { res.write("data: [DONE]\n\n"); } catch (_) {}
          try { res.end(); } catch (_) {}
        }

        const guard = setTimeout(() => endWith(""), 22000);
        cardTags
          .processText(fullText, {
            engineUrl: config.engineBaseUrl,
            maxPerTurn: config.inlineProtocols.maxWritesPerTurn,
          })
          .then((extra) => {
            clearTimeout(guard);
            endWith(extra || "");
          })
          .catch(() => {
            clearTimeout(guard);
            endWith("");
          });
      }

      upstreamResp.data.on("data", (chunk) => {
        buf += decoder.write(chunk);
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        for (let i = 0; i < lines.length; i++) {
          const rawLine = lines[i];
          const trimmed = rawLine.trim();
          if (trimmed === "data: [DONE]") continue;
          if (trimmed.startsWith("data: ")) {
            try {
              const obj = JSON.parse(trimmed.slice(6));
              if (obj.id) lastId = obj.id;
              if (obj.model) lastModel = obj.model;
              const delta = ((obj.choices || [])[0] || {}).delta || {};
              if (delta.content) fullText += delta.content;
            } catch (_) {}
          }
          res.write(rawLine + "\n");
        }
      });

      upstreamResp.data.on("end", () => {
        const tail = buf + decoder.end();
        if (tail.trim() && tail.trim() !== "data: [DONE]") {
          res.write(tail + "\n");
        }
        if (finalCards.length > 0) memory.updateRecallStats(config, finalCards);
        finishStream();
      });

      upstreamResp.data.on("error", () => {
        finishStream();
      });
    } else {
      const upstreamResp = await axios.post(targetUrl, body, { headers, timeout: 180000 });
      const data = upstreamResp.data;
      const msg = data && data.choices && data.choices[0] && data.choices[0].message;
      if (msg && typeof msg.content === "string") {
        const extra = await cardTags.processText(msg.content, {
          engineUrl: config.engineBaseUrl,
          maxPerTurn: config.inlineProtocols.maxWritesPerTurn,
        });
        if (extra) msg.content += extra;
      }
      if (finalCards.length > 0) memory.updateRecallStats(config, finalCards);
      return res.status(upstreamResp.status).json(data);
    }
  } catch (err) {
    const status = (err.response && err.response.status) || 502;
    const detail = (err.response && err.response.data) || { error: { message: err.message } };
    if (!res.headersSent) return res.status(status).json(detail);
    try { res.end(); } catch (_) {}
  }
}

// =============================================================
// Anthropic-compatible: POST /v1/messages (cache-breakpoint aware)
// =============================================================
async function handleAnthropicMessages(req, res, upstream) {
  if (!upstream.baseUrl) {
    return res.status(500).json({
      error: { message: "No upstream baseUrl configured. Set UPSTREAM_BASE_URL or configure providers in gateway.config.json." },
    });
  }

  const body = { ...req.body };
  const messages = Array.isArray(body.messages) ? body.messages.map((m) => ({ ...m })) : [];
  body.messages = messages;

  const userMessage = memory.extractMultiTurnQuery(messages, config);
  const keywords = memory.extractKeywords(userMessage);
  const recallMode = memory.isRecallMode(userMessage);

  const memRes = await memory.retrieveMemories({
    config,
    configPath: CONFIG_PATH,
    queryTerms: keywords,
    rawUserMessage: userMessage,
    messages,
  });

  const finalCards = memory.filterRecentlyPushed(memRes.cards, messages);
  memory.markCardsPushed(finalCards);

  recallLog.record({
    route: "anthropic:" + upstream.name,
    query: userMessage,
    keywords,
    recallMode,
    retrieved: memRes.log,
    finalCards,
    outcome: memRes.outcome,
    pool: memRes.debug && memRes.debug.pool,
    poolTotal: memRes.debug && memRes.debug.candidate_total,
    minScore: memRes.debug && memRes.debug.min_score,
  });

  const liveClock = clockTail.takeCurrentTime(body, true);

  // Static system hint + temporal line as separate system blocks (leaves client's cached system blocks byte-identical)
  const staticPrefix = memory.buildStaticSystemPrefix(config, CONFIG_PATH);
  const temporalLine = memory.buildTemporalLine(config.timeZone);
  if (staticPrefix || temporalLine) {
    if (typeof body.system === "string") {
      body.system = [{ type: "text", text: body.system }];
    } else if (!Array.isArray(body.system)) {
      body.system = [];
    } else {
      body.system = body.system.map((b) => ({ ...b }));
    }
    if (staticPrefix) body.system.push({ type: "text", text: staticPrefix });
    if (temporalLine) body.system.push({ type: "text", text: temporalLine });
  }

  // Volatile retrieved cards appended AFTER the last chat block's cache mark
  const dynamicContext = memory.buildContextPrefix(finalCards, recallMode, config.injectFormat);
  let appendedMemory = false;
  if (dynamicContext && messages.length > 0) {
    const lastUserIdx = messages.map((m) => m.role).lastIndexOf("user");
    if (lastUserIdx >= 0) {
      if (clockTail.countCacheMarks(body) < clockTail.CACHE_MARK_LIMIT) {
        clockTail.markChatBlock(messages[lastUserIdx]);
      }
      if (typeof messages[lastUserIdx].content === "string") {
        messages[lastUserIdx].content = [{ type: "text", text: messages[lastUserIdx].content }];
      }
      if (Array.isArray(messages[lastUserIdx].content)) {
        messages[lastUserIdx].content.push({
          type: "text",
          text: memory.buildVolatileXml(dynamicContext),
        });
        appendedMemory = true;
      }
    }
  }

  if (liveClock) {
    clockTail.appendCurrentTime(messages, liveClock, appendedMemory, false);
  }

  const targetUrl = stripSuffixV1(upstream.baseUrl) + "/v1/messages";
  const headers = buildForwardHeaders(req, upstream);
  if (!headers["anthropic-version"]) headers["anthropic-version"] = "2023-06-01";

  res.setHeader("X-Memory-Cards-Injected", String(finalCards.length));

  try {
    if (body.stream) {
      const upstreamResp = await axios.post(targetUrl, body, {
        headers,
        responseType: "stream",
        timeout: 180000,
      });

      res.setHeader("Content-Type", "text/event-stream");
      res.setHeader("Cache-Control", "no-cache");
      res.setHeader("Connection", "keep-alive");

      const decoder = new StringDecoder("utf8");
      let buf = "";
      let fullText = "";
      let lastTextIdx = 0;
      let heldStopLines = [];
      let finishing = false;

      function finishAnthropic() {
        if (finishing) return;
        finishing = true;
        function endWith(extraText) {
          try {
            if (extraText) {
              const idx = lastTextIdx + 1;
              res.write(
                "event: content_block_start\ndata: " +
                  JSON.stringify({ type: "content_block_start", index: idx, content_block: { type: "text", text: "" } }) +
                  "\n\n"
              );
              res.write(
                "event: content_block_delta\ndata: " +
                  JSON.stringify({ type: "content_block_delta", index: idx, delta: { type: "text_delta", text: extraText } }) +
                  "\n\n"
              );
              res.write(
                "event: content_block_stop\ndata: " +
                  JSON.stringify({ type: "content_block_stop", index: idx }) +
                  "\n\n"
              );
            }
            for (const line of heldStopLines) res.write(line + "\n");
          } catch (_) {}
          try { res.end(); } catch (_) {}
        }

        const guard = setTimeout(() => endWith(""), 22000);
        cardTags
          .processText(fullText, {
            engineUrl: config.engineBaseUrl,
            maxPerTurn: config.inlineProtocols.maxWritesPerTurn,
          })
          .then((extra) => {
            clearTimeout(guard);
            endWith(extra || "");
          })
          .catch(() => {
            clearTimeout(guard);
            endWith("");
          });
      }

      let holdingStop = false;
      upstreamResp.data.on("data", (chunk) => {
        buf += decoder.write(chunk);
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        for (let i = 0; i < lines.length; i++) {
          const rawLine = lines[i];
          const trimmed = rawLine.trim();
          if (trimmed === "event: message_stop") {
            holdingStop = true;
            heldStopLines.push(rawLine);
            continue;
          }
          if (holdingStop) {
            heldStopLines.push(rawLine);
            continue;
          }
          if (trimmed.startsWith("data: ")) {
            try {
              const obj = JSON.parse(trimmed.slice(6));
              if (typeof obj.index === "number") lastTextIdx = Math.max(lastTextIdx, obj.index);
              if (obj.type === "content_block_delta" && obj.delta && obj.delta.type === "text_delta") {
                fullText += obj.delta.text || "";
              }
            } catch (_) {}
          }
          res.write(rawLine + "\n");
        }
      });

      upstreamResp.data.on("end", () => {
        const tail = buf + decoder.end();
        if (tail.trim()) {
          if (holdingStop) heldStopLines.push(tail);
          else res.write(tail + "\n");
        }
        if (finalCards.length > 0) memory.updateRecallStats(config, finalCards);
        finishAnthropic();
      });

      upstreamResp.data.on("error", () => {
        finishAnthropic();
      });
    } else {
      const upstreamResp = await axios.post(targetUrl, body, { headers, timeout: 180000 });
      const data = upstreamResp.data;
      if (data && Array.isArray(data.content)) {
        const textCombined = data.content.filter((b) => b.type === "text").map((b) => b.text).join("\n");
        const extra = await cardTags.processText(textCombined, {
          engineUrl: config.engineBaseUrl,
          maxPerTurn: config.inlineProtocols.maxWritesPerTurn,
        });
        if (extra) data.content.push({ type: "text", text: extra });
      }
      if (finalCards.length > 0) memory.updateRecallStats(config, finalCards);
      return res.status(upstreamResp.status).json(data);
    }
  } catch (err) {
    const status = (err.response && err.response.status) || 502;
    const detail = (err.response && err.response.data) || { error: { message: err.message } };
    if (!res.headersSent) return res.status(status).json(detail);
    try { res.end(); } catch (_) {}
  }
}

async function handleModels(req, res, upstream) {
  if (!upstream.baseUrl) {
    return res.json({ object: "list", data: [] });
  }
  try {
    const targetUrl = stripSuffixV1(upstream.baseUrl) + "/v1/models";
    const resp = await axios.get(targetUrl, {
      headers: buildForwardHeaders(req, upstream),
      timeout: 15000,
    });
    return res.status(resp.status).json(resp.data);
  } catch (err) {
    const status = (err.response && err.response.status) || 502;
    return res.status(status).json({ error: { message: err.message } });
  }
}

// =============================================================
// Routes
// =============================================================
app.get("/health", (_req, res) => {
  res.json({
    status: "ok",
    service: "verdigris-gateway",
    injectEnabled: memory.isMemoryInjectEnabled(config, CONFIG_PATH),
    engineBaseUrl: config.engineBaseUrl,
  });
});

app.get("/debug/injection", async (req, res) => {
  const q = String(req.query.q || "").trim();
  if (!q) return res.status(400).json({ error: "missing q parameter" });
  const fakeMessages = [{ role: "user", content: q }];
  const keywords = memory.extractKeywords(q);
  const recallMode = memory.isRecallMode(q);
  const memRes = await memory.retrieveMemories({
    config,
    configPath: CONFIG_PATH,
    queryTerms: keywords,
    rawUserMessage: q,
    messages: fakeMessages,
  });
  const contextPreview = memory.buildContextPrefix(memRes.cards, recallMode, config.injectFormat);
  res.json({
    query: q,
    keywords,
    recallMode,
    outcome: memRes.outcome,
    cards: memRes.cards,
    formattedPreview: contextPreview,
    debug: memRes.debug,
  });
});

app.post("/v1/chat/completions", (req, res) => handleOpenAIChatCompletions(req, res, resolveUpstream(null)));
app.post("/v1/messages", (req, res) => handleAnthropicMessages(req, res, resolveUpstream(null)));
app.get("/v1/models", (req, res) => handleModels(req, res, resolveUpstream(null)));

// Multi-provider prefix routing (configured in gateway.config.json -> providers)
app.post("/:provider/v1/chat/completions", (req, res) => {
  const name = req.params.provider;
  if (!config.providers[name]) return res.status(404).json({ error: { message: "Unknown provider: " + name } });
  return handleOpenAIChatCompletions(req, res, resolveUpstream(name));
});
app.post("/:provider/v1/messages", (req, res) => {
  const name = req.params.provider;
  if (!config.providers[name]) return res.status(404).json({ error: { message: "Unknown provider: " + name } });
  return handleAnthropicMessages(req, res, resolveUpstream(name));
});
app.get("/:provider/v1/models", (req, res) => {
  const name = req.params.provider;
  if (!config.providers[name]) return res.status(404).json({ error: { message: "Unknown provider: " + name } });
  return handleModels(req, res, resolveUpstream(name));
});

if (require.main === module) {
  app.listen(config.port, config.host, () => {
    console.log(
      "[Verdigris Gateway] listening on http://" +
        config.host +
        ":" +
        config.port +
        " -> engine=" +
        config.engineBaseUrl
    );
  });
}

module.exports = { app, config };

"use strict";
// ============================================================
// Cache-friendly live clock tail relocation (clock_tail.js)
//
// Moves a volatile `<time_reminder>Current time: ...</time_reminder>` block
// past the prompt cache breakpoint so ticking timestamps do not invalidate
// Anthropic/OpenAI prefix caches.
// ============================================================

const CACHE_MARK_LIMIT = 4;
const CURRENT_TIME = /^<time_reminder>Current time: [^,<>\r\n]{1,40}, [+-]?\d{4,9}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?<\/time_reminder>$/u;
const CACHEABLE_TYPES = new Set(["text", "image", "document"]);

function isCacheable(block) {
  if (!CACHEABLE_TYPES.has(block && block.type)) return false;
  return block.type !== "text" || (typeof block.text === "string" && Boolean(block.text.trim()));
}

function countCacheMarks(body) {
  const system = Array.isArray(body.system) ? body.system : [];
  const tools = Array.isArray(body.tools) ? body.tools : [];
  const messageBlocks = (body.messages || []).flatMap((message) =>
    Array.isArray(message && message.content) ? message.content : []
  );
  return [...system, ...tools, ...messageBlocks].filter((block) => block && block.cache_control).length;
}

function takeCurrentTime(body, pinAutomatic = true) {
  const messages = body.messages;
  if (!Array.isArray(messages) || messages.length < 2) return null;

  const [reminder, latest] = messages.slice(-2);
  if (!reminder || reminder.role !== "user" || !latest || latest.role !== "user") return null;

  const block =
    typeof reminder.content === "string"
      ? { type: "text", text: reminder.content }
      : Array.isArray(reminder.content) && reminder.content.length === 1
      ? reminder.content[0]
      : null;

  if (!block || block.type !== "text" || typeof block.text !== "string" || !CURRENT_TIME.test(block.text)) {
    return null;
  }

  const latestBlocks =
    typeof latest.content === "string" ? [{ type: "text", text: latest.content }] : latest.content;
  if (
    !Array.isArray(latestBlocks) ||
    !latestBlocks.length ||
    latestBlocks.some((item) => item && (item.type === "tool_use" || item.type === "tool_result"))
  ) {
    return null;
  }

  const lastBlock = latestBlocks[latestBlocks.length - 1];
  if (!isCacheable(lastBlock)) return null;

  if (pinAutomatic && body.cache_control) {
    const remainingMarks = countCacheMarks(body) - Number(Boolean(block.cache_control));
    if (!lastBlock.cache_control && remainingMarks >= CACHE_MARK_LIMIT) return null;
    if (!lastBlock.cache_control) lastBlock.cache_control = body.cache_control;
    latest.content = latestBlocks;
    delete body.cache_control;
  }

  messages.splice(-2, 1);
  return { type: "text", text: block.text };
}

function appendCurrentTime(messages, clock, appendedMemory, openAI = false) {
  if (!clock) return;
  if (appendedMemory && messages.length > 0 && Array.isArray(messages[messages.length - 1].content)) {
    messages[messages.length - 1].content.push(clock);
  } else {
    messages.push({ role: "user", content: openAI ? clock.text : [clock] });
  }
}

function markChatBlock(message) {
  if (!message) return false;
  if (typeof message.content === "string" && message.content.trim()) {
    message.content = [{ type: "text", text: message.content }];
  }
  const block = Array.isArray(message.content) ? message.content[message.content.length - 1] : null;
  if (!isCacheable(block) || block.cache_control) return false;
  block.cache_control = { type: "ephemeral" };
  return true;
}

module.exports = {
  CACHE_MARK_LIMIT,
  countCacheMarks,
  takeCurrentTime,
  appendCurrentTime,
  markChatBlock,
};

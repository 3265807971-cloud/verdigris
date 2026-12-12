"use strict";
/**
 * Self-contained mock verification for Verdigris Gateway core logic.
 * Zero external network calls, zero private data.
 */

const assert = require("assert");
const path = require("path");

const gatewayDir = path.join(__dirname, "..", "gateway");
const memory = require(path.join(gatewayDir, "memory"));
const cardTags = require(path.join(gatewayDir, "card_tags"));
const clockTail = require(path.join(gatewayDir, "clock_tail"));

// 1. Length-aware query extraction (>=20 chars uses latest only; short follow-up concats)
const longMsgs = [
  { role: "user", content: "先帮我看下刚才那条配置指令有什么问题" },
  { role: "assistant", content: "好的，我看过了。" },
  { role: "user", content: "对了你还记得四月十二号我们在阳台给那盆琴叶榕取名叫小绿的事吗" },
];
const longQ = memory.extractMultiTurnQuery(longMsgs, {
  queryConstruction: { longMessageThresholdChars: 20, useLatestOnlyWhenLong: true, shortMessageConcatTurns: 3 },
});
assert.strictEqual(
  longQ,
  "对了你还记得四月十二号我们在阳台给那盆琴叶榕取名叫小绿的事吗",
  "Long user message >=20 chars must use latest only"
);

const shortMsgs = [
  { role: "user", content: "阳台小绿植" },
  { role: "assistant", content: "嗯，琴叶榕小绿。" },
  { role: "user", content: "小绿植浇水" },
];
const shortQ = memory.extractMultiTurnQuery(shortMsgs, {
  queryConstruction: { longMessageThresholdChars: 20, useLatestOnlyWhenLong: true, shortMessageConcatTurns: 3 },
});
assert.ok(shortQ.includes("阳台小绿植") && shortQ.includes("小绿植浇水"), "Related short follow-up should concat");
console.log("[PASS] length-aware multi-turn query extraction");

// 2. Context-presence deduplication (skip while visible, re-inject when evicted)
const sampleCard = {
  id: "card-balcony-1",
  name: "一起给阳台的小绿植取名",
  content: "[记录于2026-04-12]\n周日下午一起给阳台新买回来的琴叶榕取名字，最后拍板就叫小绿。",
};
const firstPass = memory.filterRecentlyPushed([sampleCard], []);
assert.strictEqual(firstPass.length, 1);
memory.markCardsPushed(firstPass);

// Still visible in messages -> should be skipped
const msgsWithCard = [
  { role: "user", content: "背景记忆：" + sampleCard.content },
  { role: "assistant", content: "记得呀，叫小绿。" },
];
const skipped = memory.filterRecentlyPushed([sampleCard], msgsWithCard);
assert.strictEqual(skipped.length, 0, "Card still visible in recent context should be skipped");

// Evicted from messages (ephemeral injection cleared) -> must re-inject on follow-up
const msgsEvicted = [
  { role: "user", content: "刚才说的那盆植物叫什么来着？" },
];
const reinjected = memory.filterRecentlyPushed([sampleCard], msgsEvicted);
assert.strictEqual(reinjected.length, 1, "Evicted card must be re-injected on follow-up");
console.log("[PASS] context-presence deduplication");

// 3. Card formatting: date + 《title》 + body; never displays raw hex ID as title
const formattedTitled = memory.formatCard(sampleCard);
assert.ok(formattedTitled.startsWith("[四月十二号]\n《一起给阳台的小绿植取名》\n"));
const formattedHexId = memory.formatCard({
  id: "a1b2c3d4e5f6",
  name: "a1b2c3d4e5f6",
  content: "[记录于2026-05-03]\n先安静听对方说完再商量调整。",
});
assert.ok(!formattedHexId.includes("《a1b2c3d4e5f6》"), "Raw hex ID must not be rendered as title");
console.log("[PASS] structured card formatting");

// 4. Inline protocols: [记住] parsing (ignoring <thinking> & code blocks) + [展开:group] offset
const sampleReply =
  "<thinking>[记住]这段思维链里的假标签绝对不能存进来，哪怕字数超过了三十个字也不行[/记住]</thinking>\n" +
  "`[记住]这段行内代码里的字面示例也不能被当成协议存进去，哪怕很长[/记住]`\n" +
  "好呀，我记下了。\n" +
  "[记住:浮现|阳台,薄荷]周末去花市给阳台的小绿找了新邻居，带回来一盆清香的薄荷并约定一起晒太阳。[/记住]\n" +
  "[记住:不浮现|共识]遇到意见分歧时先完整听对方把话说完，确认真正在意的地方再商量调整。[/记住]";
const parsedTags = cardTags.parseTags(
  sampleReply.replace(/<thinking>[\s\S]*?<\/thinking>/gi, "").replace(/`[^`\n]*`/g, "")
);
assert.strictEqual(parsedTags.length, 2);
assert.strictEqual(parsedTags[0].allowResurface, true);
assert.strictEqual(parsedTags[0].tags, "阳台,薄荷");
assert.strictEqual(parsedTags[1].allowResurface, false);

const expandMsgs = [
  { role: "user", content: "聊聊阳台" },
  { role: "assistant", content: "先翻一次。\n[展开:balcony_garden_2026]" },
  { role: "user", content: "继续说说" },
  { role: "assistant", content: "再翻一次。\n[展开:balcony_garden_2026]" },
  { role: "user", content: "还有吗" },
];
const expandReq = cardTags.findExpandRequest(expandMsgs);
assert.deepStrictEqual(expandReq, { group: "balcony_garden_2026", offset: 3 });
console.log("[PASS] inline [记住] & [展开] protocol parsing");

// 5. Cache-friendly live clock relocation
const anthBody = {
  cache_control: { type: "ephemeral" },
  messages: [
    { role: "user", content: "<time_reminder>Current time: Saturday, 2026-12-12T16:30:00</time_reminder>" },
    { role: "user", content: "今天阳台花开了吗" },
  ],
};
const clock = clockTail.takeCurrentTime(anthBody, true);
assert.ok(clock && clock.text.includes("Current time:"));
assert.strictEqual(anthBody.messages.length, 1);
assert.ok(anthBody.messages[0].content[0].cache_control, "Cache breakpoint should pin on latest chat block");
clockTail.appendCurrentTime(anthBody.messages, clock, false, false);
assert.strictEqual(anthBody.messages.length, 2);
console.log("[PASS] cache-friendly live clock relocation");

console.log("ALL GATEWAY MOCK TESTS PASSED");

"""Recall gate + query rewrite for Verdigris /inject.

Two-stage gate:
  1. Local deterministic rules:
     - Explicit recall trigger words (e.g. '还记得', '上次', '之前说过', '那次')
       guarantee need_search=True even if the model hesitates.
     - Short greetings / stickers / pure symbols / pure sentiment (<=12 chars)
       skip model & search immediately.
  2. Lightweight LLM judge (e.g. deepseek-chat, temperature=0, timeout=1.8s):
     - Decides need_search, topic rewrite, scarce keywords, date_filter, and mood.

Fail-open by design: any error, missing API key, timeout, or bad JSON returns
None and the caller falls back to searching with the raw user sentence.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger("verdigris.recall_gate")

_CACHE_TTL = 300.0
_CACHE_MAX = 256

_GREETING = re.compile(
    r"^(?:早安|早上好|早呀|早啊|午安|下午好|晚上好|晚安|你好|您好|嗨|哈喽|哈啰|"
    r"hello|hi|hey|在吗|在不在|睡了吗|吃了吗)[呀啊哦啦呢吧~～!！。,.，?？\s]*$",
    re.I,
)
_PURE_ACTION = re.compile(
    r"^(?:贴贴|抱抱|亲亲|蹭蹭|摸摸|抱一下|亲一下|抱|亲|蹭|mua|muah?)[呀啊哦啦呢吧~～!！。,.，?？\s]*$",
    re.I,
)
_ONLY_SYMBOLS = re.compile(r"^[\s\W_]+$", re.UNICODE)
_SENTIMENT_ONLY = re.compile(
    r"^(?:好累|累死|累了|好困|困了|好饿|饿了|想你了|想你|好想你|麻了|好烦|烦死|无语|好冷|好热|"
    r"好无聊|好开心|开心|呜呜|呜+|哈+|嘿嘿|嘿+|呵呵|呵+|唉+|哎+|救命"
    r")[呀啊哦啦呢吧嘛了哦的~～!！。,.，?？\s]*$",
    re.I,
)

_SYSTEM_PROMPT = "你是记忆库的召回看门人。只输出一个 JSON 对象，不要解释，不要代码块，不要多余文字。"

_USER_TEMPLATE = (
    "今天是 {today}。\n\n"
    "最近对话（旧→新）：\n{ctx}\n\n"
    "用户这一句：\n{query}\n\n"
    "请输出 JSON：\n"
    '{{"need_search": true, "topic": "", "keywords": [], "date_filter": null, "mood": "normal"}}\n\n'
    "规则：\n"
    "1. need_search：这句话是否落在一个具体话题上——具体的事件、经历、计划、困扰、观点、作品、人或物。是就 true。\n"
    "   纯寒暄、表情、撒娇、短感叹（如\"好累\"\"早安\"）没有指向任何具体事物的，false。\n"
    "   拿不准时一律 true；宁多翻，别漏翻。\n"
    "2. topic：8–40 字，只写\"要找的内容\"；补全\"那个/上次/它\"的指代；不要以\"回忆/记得\"开头；"
    "不要带亲昵称呼；不要带时间词。\n"
    "3. keywords：2–5 个稀缺词（人名、地名、专名、作品名、具体物件）；没有就给空数组 [];"
    "不要抽\"测试/问题/感觉/今天\"这类高频泛词；不许编对话里没出现过的词。\n"
    "4. date_filter：句子里有相对或明确时间（昨天/上周/几月几号）就换成 "
    '{{"start":"YYYY-MM-DD","end":"YYYY-MM-DD"}}；没有就 null。时间只放这里，不要写进 topic/keywords。\n'
    "5. mood：用户这句话的情绪——\"low\"（低落、难过、疲惫、想哭）、\"angry\"（生气、吵架、指责）、\"normal\"。"
)

_WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

_DEFAULT_FORCE_KEYWORDS = (
    "还记得",
    "上次",
    "之前说过",
    "那次",
    "记不记得",
    "之前聊过",
    "以前我们",
)


def _extract_json(text: str) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _clean_date_filter(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    start = str(value.get("start") or "").strip()
    end = str(value.get("end") or "").strip()
    pat = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    if not pat.match(start) or not pat.match(end) or start > end:
        return None
    return {"start": start, "end": end}


def _clean(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    need = obj.get("need_search")
    if not isinstance(need, bool):
        return None
    topic = obj.get("topic")
    if not isinstance(topic, str):
        topic = ""
    topic = re.sub(r"\s+", " ", topic).strip()[:80]
    keywords = obj.get("keywords")
    if not isinstance(keywords, list):
        keywords = []
    keywords = [str(k).strip()[:16] for k in keywords if str(k).strip()][:6]
    mood = obj.get("mood")
    if mood not in ("normal", "low", "angry"):
        mood = "normal"
    return {
        "need_search": need,
        "topic": topic if need else "",
        "keywords": keywords if need else [],
        "date_filter": _clean_date_filter(obj.get("date_filter")) if need else None,
        "mood": mood,
    }


class RecallGate:
    """Two-stage recall entry gate with deterministic local rules + lightweight LLM."""

    def __init__(self, config: dict[str, Any]):
        cfg = (config or {}).get("recall_gate") or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.model = str(cfg.get("model") or "deepseek-chat")
        self.base_url = str(cfg.get("base_url") or "https://api.deepseek.com/v1").rstrip("/")
        self.api_key = str(cfg.get("api_key") or "").strip()
        if "timeout_seconds" in cfg:
            self.timeout = float(cfg.get("timeout_seconds", 1.8))
        else:
            self.timeout = float(cfg.get("timeout_ms", 1800)) / 1000.0
        self.max_tokens = int(cfg.get("max_tokens", 220))
        self.temperature = float(cfg.get("temperature", 0.0))
        self.short_text_skip_len = int(cfg.get("short_text_skip_len", 12))
        self.ignore_prefixes = [
            str(p).lower() for p in (cfg.get("ignore_prefixes") or ["[sticker"]) if str(p).strip()
        ]
        self.force_keywords = [
            str(k).strip()
            for k in (cfg.get("recall_keywords_force_search") or list(_DEFAULT_FORCE_KEYWORDS))
            if str(k).strip()
        ]
        self._cache: dict[str, tuple[dict[str, Any], float]] = {}

    def _has_force_keyword(self, text: str) -> bool:
        return any(kw in text for kw in self.force_keywords)

    def _obvious_no_search(self, text: str) -> bool:
        t = (text or "").strip()
        if not t:
            return True
        if self._has_force_keyword(t):
            return False
        low = t.lower()
        if any(low.startswith(pref) or pref in low for pref in self.ignore_prefixes):
            return True
        if len(t) <= 24 and (_GREETING.match(t) or _PURE_ACTION.match(t)):
            return True
        if len(t) <= 8 and _ONLY_SYMBOLS.match(t):
            return True
        if len(t) <= self.short_text_skip_len and _SENTIMENT_ONLY.match(t):
            return True
        return False

    def _remember(self, key: str, value: dict[str, Any]) -> None:
        now = time.time()
        if len(self._cache) >= _CACHE_MAX:
            for k in [k for k, (_, ts) in self._cache.items() if now - ts >= _CACHE_TTL]:
                self._cache.pop(k, None)
            while len(self._cache) >= _CACHE_MAX:
                self._cache.pop(next(iter(self._cache)), None)
        self._cache[key] = (value, now)

    async def analyze(self, query: str, context: str = "") -> dict[str, Any] | None:
        """Return gate decision dict or None (fail-open to raw query search)."""
        if not self.enabled:
            return None
        q = (query or "").strip()
        if not q:
            return None
        forced = self._has_force_keyword(q)
        if not forced and self._obvious_no_search(q):
            return {
                "need_search": False,
                "topic": "",
                "keywords": [],
                "date_filter": None,
                "mood": "normal",
                "source": "prefilter",
            }
        if not self.api_key:
            # No external gate API key configured: return explicit local pass-through
            return {
                "need_search": True,
                "topic": "",
                "keywords": [],
                "date_filter": None,
                "mood": "normal",
                "source": "local_force" if forced else "local_pass",
            }

        ctx = (context or "").strip()[-800:]
        key = q + "\x00" + ctx[-200:]
        hit = self._cache.get(key)
        if hit and time.time() - hit[1] < _CACHE_TTL:
            out = dict(hit[0])
            out["source"] = "cache"
            return out

        now = datetime.now()
        prompt = _USER_TEMPLATE.format(
            today=now.strftime("%Y-%m-%d") + " " + _WEEKDAYS[now.weekday()],
            ctx=ctx or "（无）",
            query=q,
        )
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=1.0)) as client:
                resp = await client.post(
                    self.base_url + "/chat/completions",
                    json=payload,
                    headers={"Authorization": "Bearer " + self.api_key},
                )
                resp.raise_for_status()
                text = resp.json()["choices"][0]["message"]["content"]
            out = _clean(_extract_json(text))
            if out is None:
                logger.warning("recall_gate bad JSON: %s", str(text)[:120])
                return None
            if forced and not out["need_search"]:
                out["need_search"] = True
                out["source"] = "model_forced"
            else:
                out["source"] = "model"
            # Keep only keywords that literally appeared in the user sentence
            raw_lower = q.lower()
            out["keywords"] = [k for k in out["keywords"] if k.lower() in raw_lower]
            self._remember(key, out)
            return out
        except Exception as exc:
            logger.warning("recall_gate failed, fail-open: %s", exc)
            return None

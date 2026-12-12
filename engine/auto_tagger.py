"""Lightweight optional auto-tagger for Verdigris memory cards.

Unlike legacy dehydration pipelines, this module NEVER summarizes, compresses,
or rewrites original memory text. It only suggests a short title, domain,
and tags for new cards, with a zero-dependency local fallback when no LLM
API key is configured.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

logger = logging.getLogger("verdigris.tagger")

_SYSTEM_PROMPT = (
    "你是长期记忆卡的轻量打标器。不要改写或压缩原文，只根据正文提取标题和标签。"
    "严格输出一个 JSON 对象，不要解释，不要代码块。"
)

_USER_TEMPLATE = (
    "请为下面这条记忆卡提取 JSON：\n"
    '{{"suggested_name": "4到14字中文标题", "domain": ["1个简短分类"], "tags": ["2到5个正文原词标签"]}}\n\n'
    "规则：\n"
    "1. tags 尽量使用正文里真实出现的具体词（人、物、事件、主题），不要编造。\n"
    "2. suggested_name 简短自然，不要带标点或日期前缀。\n\n"
    "正文：\n{content}"
)

_STOP = {
    "的", "了", "是", "在", "我", "你", "他", "她", "它", "这", "那",
    "有", "和", "与", "就", "也", "都", "又", "不", "没", "会", "能",
    "要", "让", "把", "被", "从", "到", "对", "过", "给", "我们", "今天",
    "昨天", "一起", "因为", "所以", "但是", "如果", "可以", "一个",
}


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


def _local_fallback(content: str) -> dict[str, Any]:
    """Deterministic fallback title + tags when no LLM API key is configured."""
    clean = re.sub(r"^\[[^\]]+\]\s*", "", (content or "").strip())
    first_line = clean.splitlines()[0].strip() if clean else ""
    first_clause = re.split(r"[。！？!?；;\n]", first_line)[0].strip()
    suggested_name = first_clause[:16] if first_clause else "记忆片段"

    tags: list[str] = []
    try:
        import jieba

        for w in jieba.cut(clean[:400]):
            w = w.strip()
            if len(w) >= 2 and w not in _STOP and not re.match(r"^[\W_0-9]+$", w):
                if w not in tags:
                    tags.append(w)
            if len(tags) >= 4:
                break
    except Exception:
        for w in re.findall(r"[\u4e00-\u9fff]{2,6}|[A-Za-z][A-Za-z0-9_-]{2,16}", clean[:400]):
            if w not in _STOP and w not in tags:
                tags.append(w)
            if len(tags) >= 4:
                break

    return {
        "domain": ["未分类"],
        "tags": tags,
        "suggested_name": suggested_name,
    }


class AutoTagger:
    """Optional lightweight tagger for newly stored cards."""

    def __init__(self, config: dict[str, Any]):
        cfg = (config or {}).get("tagger") or {}
        gate_cfg = (config or {}).get("recall_gate") or {}
        self.api_key = str(cfg.get("api_key") or gate_cfg.get("api_key") or "").strip()
        self.base_url = str(
            cfg.get("base_url") or gate_cfg.get("base_url") or "https://api.deepseek.com/v1"
        ).rstrip("/")
        self.model = str(cfg.get("model") or gate_cfg.get("model") or "deepseek-chat")
        self.enabled = bool(cfg.get("enabled", True)) and bool(self.api_key)
        self.max_tokens = int(cfg.get("max_tokens", 256))
        self.temperature = float(cfg.get("temperature", 0.1))
        self.timeout = float(cfg.get("timeout_seconds", 10.0))

    async def analyze(self, content: str) -> dict[str, Any]:
        """Return {domain: list[str], tags: list[str], suggested_name: str}."""
        fallback = _local_fallback(content)
        if not self.enabled or not (content or "").strip():
            return fallback

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": _USER_TEMPLATE.format(content=content[:1500])},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout, connect=2.0)) as client:
                resp = await client.post(
                    self.base_url + "/chat/completions",
                    json=payload,
                    headers={"Authorization": "Bearer " + self.api_key},
                )
                resp.raise_for_status()
                text = resp.json()["choices"][0]["message"]["content"]
            parsed = _extract_json(text)
            if not parsed:
                return fallback

            raw_domain = parsed.get("domain")
            if isinstance(raw_domain, str):
                domain = [raw_domain.strip()] if raw_domain.strip() else ["未分类"]
            elif isinstance(raw_domain, list):
                domain = [str(d).strip() for d in raw_domain if str(d).strip()][:2] or ["未分类"]
            else:
                domain = ["未分类"]

            raw_tags = parsed.get("tags")
            if isinstance(raw_tags, list):
                tags = [str(t).strip().lstrip("#") for t in raw_tags if str(t).strip()][:6]
            else:
                tags = fallback["tags"]

            suggested_name = str(parsed.get("suggested_name") or "").strip()[:24] or fallback["suggested_name"]
            return {
                "domain": domain,
                "tags": tags,
                "suggested_name": suggested_name,
            }
        except Exception as exc:
            logger.warning("Auto-tagging API failed, using local fallback: %s", exc)
            return fallback

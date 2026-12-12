"""Recall time layer for Verdigris: today context, date parsing, and catalog filtering.

All functions are pure and read-only. Derived date catalog files
(`date_index.json` and `groups.json`) can be regenerated anytime via
`build_date_index.py` without modifying raw Markdown cards.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
TIMEZONE_NAME = "Asia/Shanghai"
WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
DEFAULT_INDEX_DIR = os.path.join(".", "data", "index")

_CACHE: dict[str, Any] = {"key": None, "value": None}
_CONFIGURED_INDEX_DIR: str | None = None


def configure(index_dir: str | None = None) -> None:
    """Set default derived index directory from config."""
    global _CONFIGURED_INDEX_DIR
    if index_dir:
        _CONFIGURED_INDEX_DIR = index_dir
        _CACHE["key"] = None
        _CACHE["value"] = None


def now_shanghai() -> datetime:
    return datetime.now(SHANGHAI)


def temporal_context(now: datetime | None = None) -> dict[str, str]:
    now = now or now_shanghai()
    return {
        "today": now.date().isoformat(),
        "weekday": WEEKDAYS[now.weekday()],
        "timezone": TIMEZONE_NAME,
        "now": now.isoformat(timespec="seconds"),
    }


def _catalog_paths(index_dir: str | None = None) -> tuple[str, str]:
    root = (
        index_dir
        or os.environ.get("VERDIGRIS_INDEX_DIR")
        or os.environ.get("OMBRE_DATE_INDEX_DIR")
        or _CONFIGURED_INDEX_DIR
        or DEFAULT_INDEX_DIR
    )
    return os.path.join(root, "date_index.json"), os.path.join(root, "groups.json")


def load_catalog(index_dir: str | None = None) -> dict[str, Any]:
    """Load date_index.json + groups.json with mtime-based in-memory caching."""
    index_path, groups_path = _catalog_paths(index_dir)
    try:
        stat = os.stat(index_path)
        groups_stat = os.stat(groups_path) if os.path.exists(groups_path) else None
        key = (
            index_path,
            stat.st_mtime_ns,
            stat.st_size,
            groups_path,
            groups_stat.st_mtime_ns if groups_stat else None,
            groups_stat.st_size if groups_stat else None,
        )
    except OSError:
        return {"cards": {}, "groups": {}, "status": "missing"}
    if _CACHE["key"] == key:
        return _CACHE["value"]
    try:
        with open(index_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        cards: dict[int, dict[str, Any]] = {}
        for entry in payload.get("cards", []):
            try:
                cards[int(entry["seq"])] = entry
            except (KeyError, TypeError, ValueError):
                continue
        groups: dict[str, Any] = {}
        if os.path.exists(groups_path):
            with open(groups_path, encoding="utf-8") as fh:
                raw_groups = json.load(fh)
            if isinstance(raw_groups, dict):
                groups = raw_groups
        value = {"cards": cards, "groups": groups, "status": "ok"}
    except (OSError, ValueError, TypeError):
        value = {"cards": {}, "groups": {}, "status": "error"}
    _CACHE["key"] = key
    _CACHE["value"] = value
    return value


# ---- date parsing ----

_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9,
}


def _cn_num(text: str) -> int | None:
    """Parse Chinese day/month numerals 1..31."""
    text = (text or "").strip()
    if not text:
        return None
    if text == "十":
        return 10
    if len(text) == 1:
        return _CN_DIGITS.get(text)
    if text.startswith("十"):
        return 10 + _CN_DIGITS.get(text[1:], 0)
    if len(text) == 2 and text[1] == "十":
        return _CN_DIGITS.get(text[0], 0) * 10
    if len(text) == 3 and text[1] == "十":
        return _CN_DIGITS.get(text[0], 0) * 10 + _CN_DIGITS.get(text[2], 0)
    return None


def _valid_month_day(month: int, day: int) -> bool:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    try:
        date(2000, month, day)  # leap year keeps Feb 29 valid
        return True
    except ValueError:
        return False


def _with_year(month: int, day: int, now: datetime) -> date | None:
    """No year given: use this year, roll back one year if >20 days ahead."""
    if not _valid_month_day(month, day):
        return None
    year = now.year
    limit = now.date() + timedelta(days=20)
    if limit.year == year and (month, day) > (limit.month, limit.day):
        year -= 1
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _clamp_day(year: int, month: int, day: int) -> date | None:
    while day > 0:
        try:
            return date(year, month, day)
        except ValueError:
            day -= 1
    return None


def _previous_month_day(month: int, day: int, now: datetime) -> date | None:
    """N号 without month: this month, or last month if >20 days ahead."""
    if not _valid_month_day(month, day):
        return None
    candidate = _clamp_day(now.year, now.month, day)
    if candidate is None:
        return None
    if candidate > now.date() + timedelta(days=20):
        year, prev_month = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
        return _clamp_day(year, prev_month, day)
    return candidate


_RELATIVE_DAYS = (
    ("大前天", -3),
    ("前天", -2),
    ("昨天", -1),
    ("今天", 0),
    ("明天", 1),
    ("后天", 2),
)
_RE_ISO = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_RE_CN = re.compile(r"(?<!\d)(?:(\d{4})年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_RE_WEEK = re.compile(r"(上|这|本)\s*周\s*([一二三四五六日天])")
_RE_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*[日号]")
_RE_DOT = re.compile(r"(?<![\d.A-Za-z])(\d{1,2})\.(\d{1,2})\s*[日号]")
_RE_CN_ZH = re.compile(r"([一二三四五六七八九十]{1,3})\s*月\s*([一二三四五六七八九十]{1,3})\s*[日号]")


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day) if _valid_month_day(month, day) else None
    except ValueError:
        return None


def _result(day: date, token: str, kind: str) -> dict[str, Any]:
    return {
        "date": day.isoformat(),
        "window": [(day - timedelta(days=1)).isoformat(), (day + timedelta(days=1)).isoformat()],
        "token": token,
        "kind": kind,
    }


def parse_date_filter(query: str, now: datetime | None = None) -> dict[str, Any] | None:
    """Return {date, window, token, kind} or None.

    Explicit calendar dates take priority over conversational relative words
    such as '今天' or '昨天' when both appear in the same sentence.
    """
    if not isinstance(query, str) or not query.strip():
        return None
    now = now or now_shanghai()
    today = now.date()
    text = query.strip()

    match = _RE_ISO.search(text)
    if match:
        year, month, day = (int(part) for part in match.groups())
        resolved = _safe_date(year, month, day)
        if resolved:
            return _result(resolved, match.group(0), "absolute")

    match = _RE_CN.search(text)
    if match:
        year_s, month_s, day_s = match.groups()
        resolved = (
            _with_year(int(month_s), int(day_s), now)
            if year_s is None
            else _safe_date(int(year_s), int(month_s), int(day_s))
        )
        if resolved:
            return _result(resolved, match.group(0), "absolute")

    match = _RE_CN_ZH.search(text)
    if match:
        month_i, day_i = _cn_num(match.group(1)), _cn_num(match.group(2))
        if month_i and day_i:
            resolved = _with_year(month_i, day_i, now)
            if resolved:
                return _result(resolved, match.group(0), "absolute")

    match = _RE_WEEK.search(text)
    if match:
        target = "一二三四五六日天".index(match.group(2)) % 7
        week_start = today - timedelta(days=today.weekday())
        if match.group(1) == "上":
            week_start -= timedelta(days=7)
        resolved = week_start + timedelta(days=target)
        return _result(resolved, match.group(0), "weekday")

    match = _RE_DOT.search(text)
    if match:
        resolved = _with_year(int(match.group(1)), int(match.group(2)), now)
        if resolved:
            return _result(resolved, match.group(0), "absolute")

    for token, delta in _RELATIVE_DAYS:
        if token in text:
            resolved = today + timedelta(days=delta)
            return _result(resolved, token, "relative")

    match = _RE_DAY.search(text)
    if match:
        resolved = _previous_month_day(today.month, int(match.group(1)), now)
        if resolved:
            return _result(resolved, match.group(0), "relative")
    return None


# ---- candidate filtering ----

def _seq_of(card: dict[str, Any]) -> int | None:
    try:
        return int((card.get("metadata") or {}).get("seq"))
    except (TypeError, ValueError):
        return None


def _matched_groups(groups: dict[str, Any], target: str) -> tuple[dict[str, set[int]], dict[str, Any]]:
    matched: dict[str, set[int]] = {}
    details: dict[str, Any] = {}
    for name, group in (groups or {}).items():
        bounds = group.get("range") if isinstance(group, dict) else None
        if not (isinstance(bounds, list) and len(bounds) == 2):
            continue
        if bounds[0] <= target <= bounds[1]:
            members = [seq for seq in group.get("member_seqs", []) if type(seq) is int]
            if members:
                matched[name] = set(members)
                details[name] = {
                    "signpost": group.get("signpost"),
                    "signpost_seq": group.get("signpost_seq"),
                    "anchor_seq": group.get("anchor_seq"),
                    "member_seqs": members,
                }
    return matched, details


def apply_date_filter(
    candidates: list[dict[str, Any]],
    query: str,
    now: datetime | None = None,
    index_dir: str | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Narrow candidate pool by an explicit date in the query."""
    now = now or now_shanghai()
    info = temporal_context(now)
    parsed = parse_date_filter(query, now)
    if not parsed:
        return {
            "applied": False,
            "reason": "no_date_filter",
            "cards": list(candidates),
            "context": info,
        }
    catalog = catalog if catalog is not None else load_catalog(index_dir)
    if catalog.get("status") != "ok":
        return {
            "applied": False,
            "reason": "catalog_" + str(catalog.get("status", "error")),
            "cards": list(candidates),
            "context": info,
            "date_filter": parsed,
        }

    target = parsed["date"]
    window_start, window_end = parsed["window"]
    groups, group_details = _matched_groups(catalog.get("groups") or {}, target)
    group_members: set[int] = set().union(*groups.values()) if groups else set()
    cards_by_seq = catalog.get("cards") or {}

    kept: list[dict[str, Any]] = []
    reasons: dict[int | None, str] = {}
    filtered_out: list[int | None] = []
    for card in candidates:
        seq = _seq_of(card)
        entry = cards_by_seq.get(seq) if seq is not None else None
        if entry is None:
            kept.append(card)
            reasons[seq] = "unknown_card"
            continue
        dates = [str(value) for value in entry.get("filterable_dates") or []]
        if not dates:
            kept.append(card)
            reasons[seq] = "no_confident_date"
            continue
        if any(window_start <= value <= window_end for value in dates):
            kept.append(card)
            reasons[seq] = "verified_date"
            continue
        if seq in group_members:
            kept.append(card)
            reasons[seq] = "event_group"
            continue
        filtered_out.append(seq)

    window_hits = [
        card for card in kept if reasons.get(_seq_of(card)) in ("verified_date", "event_group")
    ]
    fallback = not window_hits
    if fallback:
        kept = list(candidates)

    return {
        "applied": True,
        "fallback": fallback,
        "date_filter": parsed,
        "context": info,
        "cards": kept,
        "reasons": reasons,
        "groups": sorted(groups),
        "group_details": group_details,
        "event_group_added": (
            sorted(seq for seq, reason in reasons.items() if reason == "event_group" and seq is not None)
            if not fallback
            else []
        ),
        "filtered_out": filtered_out if not fallback else [],
        "pool_before": len(candidates),
        "pool_after": len(kept),
    }


def primary_date(seq: int, catalog: dict[str, Any] | None = None, index_dir: str | None = None) -> str | None:
    catalog = catalog or load_catalog(index_dir)
    entry = (catalog.get("cards") or {}).get(seq)
    if not entry:
        return None
    return entry.get("primary_date")

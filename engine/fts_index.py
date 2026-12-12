"""Keyword FTS5 index for Verdigris: jieba tokenization + SQLite FTS5 (BM25).

Design principles:
- Derived index only; missing or corrupt index fails open (returns {}) so recall never crashes.
- Atomic rebuild via temp file + os.replace().
- Signature tracks card id, length, name, tags, and domain; edits trigger background refresh.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
from typing import Any

import jieba

DEFAULT_DB_PATH = os.path.join(".", "data", "state", "cards_fts.db")

_PUNCT = re.compile(r"^[\W_]+$")
_STOP = set(
    "的 了 是 在 我 你 他 她 它 这 那 有 和 与 但 而 就 也 都 又 不 没 会 能 要 让 把 被 "
    "从 到 向 对 过 给 吧 吗 呢 啊 哦 嗯 什么 怎么 还 可以 一个 知道 觉得 其实 已经 "
    "比较 然后 所以 因为 但是 如果 只是 很 太 真 好 多 少 大 小 自己 一点 这个 那个".split()
)

_lock = threading.Lock()
_db_path = DEFAULT_DB_PATH
_sig: str | None = None
_bg = {"running": False}


def configure(state_dir: str | None = None, custom_words: list[str] | None = None) -> None:
    """Configure derived FTS5 database path and optional custom jieba dictionary words."""
    global _db_path, _sig
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
        _db_path = os.path.join(state_dir, "cards_fts.db")
        _sig = None
    for word in custom_words or []:
        w = str(word).strip()
        if w:
            try:
                jieba.add_word(w)
            except Exception:
                pass


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for w in jieba.cut(str(text or "")):
        w = w.strip().lower()
        if not w or _PUNCT.match(w) or w in _STOP:
            continue
        out.append(w)
    return out


def _fields(bucket: dict[str, Any]) -> tuple[str, str, str]:
    meta = bucket.get("metadata", {}) or {}
    name = str(meta.get("name") or "")
    tags = " ".join(str(t) for t in (meta.get("tags") or []))
    domain = " ".join(str(t) for t in (meta.get("domain") or []))
    body = str(bucket.get("content") or "")
    return (
        " ".join(tokens(name)),
        " ".join(tokens(tags + " " + domain)),
        " ".join(tokens(body)),
    )


def _signature(buckets: list[dict[str, Any]]) -> str:
    h = hashlib.sha1()
    for b in sorted(buckets, key=lambda x: str(x.get("id") or "")):
        m = b.get("metadata", {}) or {}
        h.update(
            (
                "%s|%d|%s|%s|%s\n"
                % (
                    b.get("id"),
                    len(str(b.get("content") or "")),
                    m.get("name", ""),
                    "|".join(str(t) for t in (m.get("tags") or [])),
                    "|".join(str(t) for t in (m.get("domain") or [])),
                )
            ).encode("utf-8")
        )
    return h.hexdigest()


def _build(buckets: list[dict[str, Any]], db_path: str | None = None) -> None:
    target = db_path or _db_path
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    tmp = target + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    conn = sqlite3.connect(tmp)
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE cards_fts USING fts5("
            "id UNINDEXED, name, tags, body, tokenize='unicode61 remove_diacritics 0')"
        )
        rows = []
        for b in buckets:
            n, t, body = _fields(b)
            rows.append((str(b.get("id") or ""), n, t, body))
        conn.executemany(
            "INSERT INTO cards_fts (id, name, tags, body) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, target)
    try:
        with open(target + ".sig", "w", encoding="utf-8") as fh:
            fh.write(_signature(buckets))
    except Exception:
        pass


def ensure_fresh(buckets: list[dict[str, Any]], force: bool = False) -> bool:
    """Rebuild synchronously if the bucket signature changed."""
    global _sig
    try:
        sig = _signature(buckets)
        if not force and sig == _sig and os.path.exists(_db_path):
            return False
        with _lock:
            if not force and sig == _sig and os.path.exists(_db_path):
                return False
            _build(buckets, _db_path)
            _sig = sig
        return True
    except Exception as exc:
        print(f"[fts] ensure_fresh failed, skip: {exc}")
        return False


def maybe_refresh(buckets: list[dict[str, Any]]) -> bool:
    """Schedule a non-blocking background rebuild when card content/tags change."""
    global _sig
    try:
        sig_path = _db_path + ".sig"
        if _sig is None and os.path.exists(sig_path):
            try:
                with open(sig_path, encoding="utf-8") as fh:
                    _sig = fh.read().strip()
            except Exception:
                _sig = None
        sig = _signature(buckets)
        if sig == _sig and os.path.exists(_db_path):
            return False
        if _bg["running"]:
            return False
        _bg["running"] = True

        def _job() -> None:
            global _sig
            try:
                with _lock:
                    _build(buckets, _db_path)
                    _sig = sig
            except Exception as exc:
                print(f"[fts] background build failed, skip: {exc}")
            finally:
                _bg["running"] = False

        threading.Thread(target=_job, daemon=True).start()
        return True
    except Exception as exc:
        print(f"[fts] maybe_refresh failed, skip: {exc}")
        return False


def _match_expr(query_text: str) -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for t in tokens(query_text):
        if t in seen:
            continue
        seen.add(t)
        parts.append('"%s"' % t.replace('"', '""'))
    return " OR ".join(parts)


def search(query_text: str, limit: int = 300, db_path: str | None = None) -> dict[str, float]:
    """Return {card_id: positive_bm25_score}. Returns {} on missing index or empty query."""
    target = db_path or _db_path
    if not os.path.exists(target):
        return {}
    q = _match_expr(query_text)
    if not q:
        return {}
    try:
        conn = sqlite3.connect(target, timeout=2)
        try:
            rows = conn.execute(
                "SELECT id, bm25(cards_fts, 3.0, 2.0, 1.0) FROM cards_fts WHERE cards_fts MATCH ? "
                "ORDER BY bm25(cards_fts, 3.0, 2.0, 1.0) LIMIT ?",
                (q, int(limit)),
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[fts] search failed, skip: {exc}")
        return {}
    return {str(r[0]): -float(r[1]) for r in rows}

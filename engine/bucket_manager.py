"""Memory card (bucket) manager for Verdigris.

Stores each memory card as a plain Markdown file with YAML frontmatter.
Appends new cards without automatic merging or rewriting original prose.
Derived in part from Ombre-Brain (MIT License).
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import frontmatter
from rapidfuzz import fuzz

from utils import generate_bucket_id, now_iso, safe_path, sanitize_name

logger = logging.getLogger("verdigris.bucket")


def _normalize_str_list(values: Any) -> list[str]:
    """Ensure YAML tags/domains are always strings (prevents int/date YAML parse crashes)."""
    if not values:
        return []
    if isinstance(values, str):
        values = re.split(r"[,，]", values)
    out: list[str] = []
    for item in values:
        s = str(item).strip().lstrip("#")
        if s and s not in out:
            out.append(s)
    return out


class BucketManager:
    """Plain-Markdown + YAML frontmatter card storage and search."""

    def __init__(self, config: dict[str, Any], embedding_engine: Any = None):
        storage_cfg = (config or {}).get("storage") or {}
        self.base_dir = storage_cfg.get("cards_dir") or config["buckets_dir"]
        self.permanent_dir = os.path.join(self.base_dir, "permanent")
        self.dynamic_dir = os.path.join(self.base_dir, "dynamic")
        self.archive_dir = os.path.join(self.base_dir, "archive")

        matching_cfg = (config or {}).get("matching") or {}
        self.fuzzy_threshold = float(matching_cfg.get("fuzzy_threshold", 50))
        self.max_results = int(matching_cfg.get("max_results", 5))

        scoring = (config or {}).get("scoring_weights") or {}
        self.w_topic = float(scoring.get("topic_relevance", 4.0))
        self.w_time = float(scoring.get("time_proximity", 1.5))
        self.content_weight = float(scoring.get("content_weight", 1.0))

        self.embedding_engine = embedding_engine

    async def _next_seq(self) -> int:
        max_seq = 0
        if not os.path.isdir(self.base_dir):
            return 1
        for root, dirs, files in os.walk(self.base_dir):
            dirs[:] = [d for d in dirs if d != "archive" and "bak" not in d]
            for fn in files:
                if not fn.endswith(".md") or ".bak" in fn:
                    continue
                try:
                    with open(os.path.join(root, fn), encoding="utf-8") as fh:
                        txt = fh.read(2048)
                    m = re.search(r"^seq:\s*(\d+)", txt, re.M)
                    if m:
                        max_seq = max(max_seq, int(m.group(1)))
                except Exception:
                    continue
        return max_seq + 1

    async def create(
        self,
        content: str,
        tags: list[str] | None = None,
        domain: list[str] | None = None,
        bucket_type: str = "dynamic",
        name: str | None = None,
        protected: bool = False,
        seq: int = 0,
        allow_resurface: Optional[bool] = None,
        event_date: str | None = None,
    ) -> str:
        """Create a new Markdown memory card (append-only, never overwrites existing cards)."""
        bucket_id = generate_bucket_id()
        if seq <= 0:
            try:
                seq = await self._next_seq()
            except Exception as exc:
                logger.warning("_next_seq failed, falling back to seq=1: %s", exc)
                seq = 1

        bucket_name = sanitize_name(name) if name else bucket_id
        clean_domain = _normalize_str_list(domain) or ["未分类"]
        clean_tags = _normalize_str_list(tags)

        metadata: dict[str, Any] = {
            "id": bucket_id,
            "name": bucket_name,
            "tags": clean_tags,
            "domain": clean_domain,
            "type": bucket_type,
            "created": now_iso(),
            "last_active": now_iso(),
            "activation_count": 0,
            "seq": seq if seq > 0 else None,
        }
        if event_date:
            metadata["event_date"] = str(event_date)
        if protected:
            metadata["protected"] = True
        if isinstance(allow_resurface, bool):
            metadata["allow_resurface"] = allow_resurface

        post = frontmatter.Post(content, **metadata)

        type_dir = self.permanent_dir if bucket_type == "permanent" else self.dynamic_dir
        primary_domain = sanitize_name(clean_domain[0]) if clean_domain else "未分类"
        target_dir = os.path.join(type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)

        filename = (
            f"{bucket_name}_{bucket_id}.md"
            if bucket_name and bucket_name != bucket_id
            else f"{bucket_id}.md"
        )
        file_path = safe_path(target_dir, filename)

        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write(frontmatter.dumps(post))

        logger.info("Created card: %s (%s) -> %s/", bucket_id, bucket_name, primary_domain)
        return bucket_id

    async def get(self, bucket_id: str) -> Optional[dict[str, Any]]:
        if not bucket_id or not isinstance(bucket_id, str):
            return None
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return None
        return self._load_bucket(file_path)

    def _move_bucket(self, file_path: str, target_type_dir: str, domain: list[str] | None = None) -> str:
        primary_domain = sanitize_name(domain[0]) if domain else "未分类"
        target_dir = os.path.join(target_type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)
        filename = os.path.basename(file_path)
        new_path = safe_path(target_dir, filename)
        if os.path.normpath(file_path) != os.path.normpath(new_path):
            shutil.move(file_path, str(new_path))
        return str(new_path)

    async def update(self, bucket_id: str, **kwargs: Any) -> bool:
        """Update card content or metadata fields without writing legacy score fields."""
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        try:
            post = frontmatter.load(file_path)
        except Exception as exc:
            logger.warning("Failed to load card %s for update: %s", file_path, exc)
            return False

        if "content" in kwargs:
            post.content = str(kwargs["content"])
        if "tags" in kwargs:
            post["tags"] = _normalize_str_list(kwargs["tags"])
        if isinstance(kwargs.get("allow_resurface"), bool):
            post["allow_resurface"] = kwargs["allow_resurface"]
        if "domain" in kwargs:
            post["domain"] = _normalize_str_list(kwargs["domain"]) or ["未分类"]
        if "name" in kwargs:
            post["name"] = sanitize_name(kwargs["name"])
        if "resolved" in kwargs:
            post["resolved"] = bool(kwargs["resolved"])
        if "protected" in kwargs:
            post["protected"] = bool(kwargs["protected"])
        if "digested" in kwargs:
            post["digested"] = bool(kwargs["digested"])
        if "event_date" in kwargs:
            post["event_date"] = str(kwargs["event_date"])
        if "summary" in kwargs:
            post["summary"] = str(kwargs["summary"])
        if "keywords" in kwargs:
            post["keywords"] = _normalize_str_list(kwargs["keywords"])
        if "seq" in kwargs:
            post["seq"] = int(kwargs["seq"])
        if "activation_count" in kwargs:
            post["activation_count"] = max(0, int(kwargs["activation_count"]))

        post["last_active"] = now_iso()

        try:
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(frontmatter.dumps(post))
        except OSError as exc:
            logger.error("Failed to write card update %s: %s", file_path, exc)
            return False

        domain = _normalize_str_list(post.get("domain")) or ["未分类"]
        is_now_locked = bool(post.get("protected"))
        if is_now_locked and post.get("type") != "permanent":
            post["type"] = "permanent"
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(frontmatter.dumps(post))
            self._move_bucket(file_path, self.permanent_dir, domain)
        elif not is_now_locked and post.get("type") == "permanent":
            post["type"] = "dynamic"
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(frontmatter.dumps(post))
            self._move_bucket(file_path, self.dynamic_dir, domain)

        return True

    async def delete(self, bucket_id: str) -> bool:
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False
        try:
            os.remove(file_path)
            return True
        except OSError as exc:
            logger.error("Failed to delete card %s: %s", file_path, exc)
            return False

    async def archive(self, bucket_id: str) -> bool:
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False
        try:
            post = frontmatter.load(file_path)
            domain = _normalize_str_list(post.get("domain")) or ["未分类"]
            primary_domain = sanitize_name(domain[0])
            archive_subdir = os.path.join(self.archive_dir, primary_domain)
            os.makedirs(archive_subdir, exist_ok=True)
            dest = safe_path(archive_subdir, os.path.basename(file_path))
            post["type"] = "archived"
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(frontmatter.dumps(post))
            shutil.move(file_path, str(dest))
            return True
        except Exception as exc:
            logger.error("Failed to archive card %s: %s", bucket_id, exc)
            return False

    async def unarchive(self, bucket_id: str) -> bool:
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False
        try:
            post = frontmatter.load(file_path)
            domain = _normalize_str_list(post.get("domain")) or ["未分类"]
            primary_domain = sanitize_name(domain[0])
            dynamic_subdir = os.path.join(self.dynamic_dir, primary_domain)
            os.makedirs(dynamic_subdir, exist_ok=True)
            dest = safe_path(dynamic_subdir, os.path.basename(file_path))
            post["type"] = "dynamic"
            post["resolved"] = False
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(frontmatter.dumps(post))
            shutil.move(file_path, str(dest))
            return True
        except Exception as exc:
            logger.error("Failed to unarchive card %s: %s", bucket_id, exc)
            return False

    async def search(
        self,
        query: str,
        limit: int | None = None,
        domain_filter: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Keyword + fuzzy + optional embedding search used for similarity advisory & UI."""
        if not query or not query.strip():
            return []
        limit = limit or self.max_results
        all_buckets = await self.list_all(include_archive=False)
        if not all_buckets:
            return []

        if domain_filter:
            filter_set = {str(d).lower() for d in domain_filter}
            candidates = [
                b for b in all_buckets
                if {str(d).lower() for d in (b["metadata"].get("domain") or [])} & filter_set
            ] or all_buckets
        else:
            candidates = all_buckets

        q_norm = query.strip().lower()
        literal_ids: set[str] = set()
        if len(q_norm) >= 2:
            for b in candidates:
                meta = b.get("metadata") or {}
                hay = "\n".join(
                    (
                        str(meta.get("name", "")).lower(),
                        " ".join(str(d).lower() for d in (meta.get("domain") or [])),
                        " ".join(str(t).lower() for t in (meta.get("tags") or [])),
                        (b.get("content") or "").lower(),
                    )
                )
                if q_norm in hay:
                    literal_ids.add(b["id"])

        if self.embedding_engine and self.embedding_engine.enabled:
            try:
                vector_results = await self.embedding_engine.search_similar(query, top_k=50)
                if vector_results:
                    vector_ids = {bid for bid, _ in vector_results}
                    emb_candidates = [
                        b for b in candidates if b["id"] in vector_ids or b["id"] in literal_ids
                    ]
                    if emb_candidates:
                        candidates = emb_candidates
            except Exception as exc:
                logger.warning("Embedding pre-filter failed, using fuzzy only: %s", exc)

        scored: list[dict[str, Any]] = []
        weight_sum = self.w_topic + self.w_time
        for bucket in candidates:
            meta = bucket.get("metadata") or {}
            try:
                topic_score = self._calc_topic_score(query, bucket)
                time_score = self._calc_time_score(meta)
                total = topic_score * self.w_topic + time_score * self.w_time
                normalized = (total / weight_sum) * 100.0 if weight_sum > 0 else 0.0
                if normalized >= self.fuzzy_threshold or bucket["id"] in literal_ids:
                    if meta.get("resolved", False):
                        normalized *= 0.3
                    row = dict(bucket)
                    row["score"] = round(normalized, 2)
                    scored.append(row)
            except Exception as exc:
                logger.warning("Scoring failed for card %s: %s", bucket.get("id", "?"), exc)

        scored.sort(key=lambda x: (x["id"] in literal_ids, x.get("score", 0.0)), reverse=True)
        return scored[:limit]

    def _calc_topic_score(self, query: str, bucket: dict[str, Any]) -> float:
        """Text dimension relevance (0..1); casts all metadata fields to str safely."""
        meta = bucket.get("metadata") or {}
        q = str(query or "")
        name_score = fuzz.partial_ratio(q, str(meta.get("name") or "")) * 3.0
        domain_score = (
            max((fuzz.partial_ratio(q, str(d)) for d in (meta.get("domain") or [])), default=0.0)
            * 2.5
        )
        tag_score = (
            max((fuzz.partial_ratio(q, str(tag)) for tag in (meta.get("tags") or [])), default=0.0)
            * 2.0
        )
        content_score = fuzz.partial_ratio(q, str(bucket.get("content") or "")[:1000]) * self.content_weight
        return (name_score + domain_score + tag_score + content_score) / (
            100.0 * (3.0 + 2.5 + 2.0 + self.content_weight)
        )

    def _calc_time_score(self, meta: dict[str, Any]) -> float:
        last_active_str = meta.get("last_active") or meta.get("created") or ""
        try:
            last_active = datetime.fromisoformat(str(last_active_str)[:19])
            days = max(0.0, (datetime.now() - last_active).total_seconds() / 86400.0)
        except (ValueError, TypeError):
            days = 30.0
        return math.exp(-0.02 * days)

    async def list_all(self, include_archive: bool = False) -> list[dict[str, Any]]:
        """Recursively list all Markdown cards under cards_dir (supports flat or subdir layout)."""
        buckets: list[dict[str, Any]] = []
        if not os.path.isdir(self.base_dir):
            return buckets

        seen_ids: set[str] = set()
        for root, dirs, files in os.walk(self.base_dir):
            dirs[:] = [
                d for d in dirs
                if "bak" not in d and (include_archive or d != "archive")
            ]
            for filename in sorted(files):
                if not filename.endswith(".md") or ".bak" in filename:
                    continue
                file_path = os.path.join(root, filename)
                bucket = self._load_bucket(file_path)
                if bucket and bucket["id"] not in seen_ids:
                    seen_ids.add(bucket["id"])
                    buckets.append(bucket)
        return buckets

    async def get_stats(self) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "permanent_count": 0,
            "dynamic_count": 0,
            "archive_count": 0,
            "total_size_kb": 0.0,
            "domains": {},
        }
        all_cards = await self.list_all(include_archive=True)
        for card in all_cards:
            meta = card.get("metadata") or {}
            ctype = str(meta.get("type") or "dynamic")
            if ctype == "permanent":
                stats["permanent_count"] += 1
            elif ctype == "archived":
                stats["archive_count"] += 1
            else:
                stats["dynamic_count"] += 1
            fpath = card.get("path")
            if fpath and os.path.exists(fpath):
                try:
                    stats["total_size_kb"] += os.path.getsize(fpath) / 1024.0
                except OSError:
                    pass
            for d in _normalize_str_list(meta.get("domain")):
                stats["domains"][d] = stats["domains"].get(d, 0) + 1
        stats["total_size_kb"] = round(stats["total_size_kb"], 2)
        return stats

    def _find_bucket_file(self, bucket_id: str) -> Optional[str]:
        if not bucket_id or not os.path.isdir(self.base_dir):
            return None
        for root, dirs, files in os.walk(self.base_dir):
            dirs[:] = [d for d in dirs if "bak" not in d]
            for fname in files:
                if not fname.endswith(".md") or ".bak" in fname:
                    continue
                name_part = fname[:-3]
                if name_part == bucket_id or name_part.endswith(f"_{bucket_id}"):
                    return os.path.join(root, fname)
                fpath = os.path.join(root, fname)
                try:
                    with open(fpath, encoding="utf-8") as fh:
                        head = fh.read(512)
                    if re.search(rf"^id:\s*['\"]?{re.escape(bucket_id)}['\"]?\s*$", head, re.M):
                        return fpath
                except Exception:
                    continue
        return None

    def _load_bucket(self, file_path: str) -> Optional[dict[str, Any]]:
        try:
            post = frontmatter.load(file_path)
            meta = dict(post.metadata)
            # Normalize tags and domain to strings defensively
            if "tags" in meta:
                meta["tags"] = _normalize_str_list(meta["tags"])
            if "domain" in meta:
                meta["domain"] = _normalize_str_list(meta["domain"])
            card_id = str(meta.get("id") or Path(file_path).stem)
            meta.setdefault("id", card_id)
            return {
                "id": card_id,
                "metadata": meta,
                "content": post.content,
                "path": file_path,
            }
        except Exception as exc:
            logger.warning("Failed to load card %s: %s", file_path, exc)
            return None

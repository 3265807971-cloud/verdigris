"""Embedding generation + SQLite vector storage + cosine similarity search.

Calls an OpenAI-compatible embedding endpoint (e.g. BAAI/bge-m3) and stores
derived vectors in SQLite. Zero local GPU/model inference required.
Derived in part from Ombre-Brain (MIT License).
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from typing import Any

from openai import AsyncOpenAI

from utils import now_iso

logger = logging.getLogger("verdigris.embedding")


class EmbeddingEngine:
    """Embedding generation, SQLite persistence, and cosine similarity search."""

    def __init__(self, config: dict[str, Any]):
        embed_cfg = (config or {}).get("embedding") or {}
        storage_cfg = (config or {}).get("storage") or {}

        self.api_key = str(embed_cfg.get("api_key") or "").strip()
        self.base_url = str(embed_cfg.get("base_url") or "https://api.siliconflow.cn/v1").strip()
        self.model = str(embed_cfg.get("model") or "BAAI/bge-m3").strip()
        self.enabled = bool(self.api_key) and bool(embed_cfg.get("enabled", True))

        state_dir = storage_cfg.get("state_dir") or config.get("buckets_dir") or "."
        self.db_path = os.path.join(state_dir, "embeddings.db")

        if self.enabled:
            self.client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=30.0,
            )
        else:
            self.client = None

        self._init_db()

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS embeddings (
                    bucket_id TEXT PRIMARY KEY,
                    embedding TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    async def generate_and_store(self, bucket_id: str, content: str) -> bool:
        if not self.enabled or not content or not content.strip():
            return False
        try:
            embedding = await self._generate_embedding(content)
            if not embedding:
                return False
            self._store_embedding(bucket_id, embedding)
            return True
        except Exception as exc:
            logger.warning("Embedding generation failed for %s: %s", bucket_id, exc)
            return False

    async def _generate_embedding(self, text: str) -> list[float]:
        if not self.client:
            return []
        truncated = text[:2000]
        try:
            response = await self.client.embeddings.create(
                model=self.model,
                input=truncated,
            )
            if response.data and len(response.data) > 0:
                return list(response.data[0].embedding)
            return []
        except Exception as exc:
            logger.warning("Embedding API call failed: %s", exc)
            return []

    def _store_embedding(self, bucket_id: str, embedding: list[float]) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO embeddings (bucket_id, embedding, updated_at) VALUES (?, ?, ?)",
                (bucket_id, json.dumps(embedding), now_iso()),
            )
            conn.commit()
        finally:
            conn.close()

    def delete_embedding(self, bucket_id: str) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DELETE FROM embeddings WHERE bucket_id = ?", (bucket_id,))
            conn.commit()
        finally:
            conn.close()

    async def get_embedding(self, bucket_id: str) -> list[float] | None:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT embedding FROM embeddings WHERE bucket_id = ?",
                (bucket_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return None

    async def search_similar(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        if not self.enabled:
            return []
        query_embedding = await self._generate_embedding(query)
        if not query_embedding:
            return []

        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT bucket_id, embedding FROM embeddings").fetchall()
        finally:
            conn.close()

        if not rows:
            return []

        results: list[tuple[str, float]] = []
        for bucket_id, emb_json in rows:
            try:
                stored_embedding = json.loads(emb_json)
                sim = self._cosine_similarity(query_embedding, stored_embedding)
                results.append((str(bucket_id), sim))
            except Exception:
                continue

        results.sort(key=lambda item: item[1], reverse=True)
        return results[:top_k]

    @staticmethod
    def _cosine_similarity(a: list[float], b: list[float]) -> float:
        if len(a) != len(b) or not a:
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = math.sqrt(sum(x * x for x in a))
        norm_b = math.sqrt(sum(x * x for x in b))
        if norm_a == 0.0 or norm_b == 0.0:
            return 0.0
        return dot / (norm_a * norm_b)

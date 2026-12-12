#!/usr/bin/env python3
"""Self-contained mock verification for Verdigris Engine.

Uses ONLY the fictional example cards in examples/cards/ inside a temporary
sandbox directory (zero writes to examples/, zero external API calls needed).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ENGINE_DIR = os.path.join(REPO_ROOT, "engine")
EXAMPLES_DIR = os.path.join(REPO_ROOT, "examples")
sys.path.insert(0, ENGINE_DIR)


async def run_tests() -> None:
    tmp = tempfile.mkdtemp(prefix="verdigris_test_")
    try:
        cards_dir = os.path.join(tmp, "cards")
        index_dir = os.path.join(tmp, "index")
        state_dir = os.path.join(tmp, "state")
        shutil.copytree(os.path.join(EXAMPLES_DIR, "cards"), cards_dir)

        # Add a synthetic card with numeric/date-like tags and seq=14 to verify YAML safety & storyline expand
        extra_card = os.path.join(cards_dir, "0014-balcony-mint.md")
        with open(extra_card, "w", encoding="utf-8") as fh:
            fh.write(
                "---\n"
                "seq: 14\n"
                "name: \"阳台新添了一盆薄荷\"\n"
                "created: \"2026-04-28\"\n"
                "event_date: \"2026-04-28\"\n"
                "type: \"dynamic\"\n"
                "tags:\n"
                "  - 2026\n"
                "  - \"薄荷\"\n"
                "  - \"阳台\"\n"
                "allow_resurface: true\n"
                "---\n\n"
                "[事件日期: 2026-04-28]\n\n"
                "周末去花市给小绿找了新邻居，带回来一盆香气很清爽的薄荷，放在阳台晒太阳。\n"
            )

        os.environ["VERDIGRIS_CARDS_DIR"] = cards_dir
        os.environ["VERDIGRIS_INDEX_DIR"] = index_dir
        os.environ["VERDIGRIS_STATE_DIR"] = state_dir
        os.environ["VERDIGRIS_RECALL_GATE_API_KEY"] = ""
        os.environ["VERDIGRIS_EMBEDDING_API_KEY"] = ""

        import build_date_index
        import date_layer
        import fts_index
        from bucket_manager import BucketManager
        from recall_gate import RecallGate
        from utils import load_config

        cfg = load_config(os.path.join(EXAMPLES_DIR, "config.example.yaml"))
        summary = build_date_index.build_index(
            cards_dir,
            index_dir,
            os.path.join(EXAMPLES_DIR, "event-groups.example.yaml"),
        )
        assert summary["cards_indexed"] == 3, f"expected 3 cards indexed, got {summary}"
        assert summary["groups_indexed"] == 2, f"expected 2 groups indexed, got {summary}"
        print("[PASS] build_date_index:", summary)

        # 1) BucketManager loads cards & survives numeric YAML tags
        mgr = BucketManager(cfg)
        cards = await mgr.list_all()
        assert len(cards) == 3, f"expected 3 cards, got {len(cards)}"
        score = mgr._calc_topic_score("2026 薄荷 阳台", cards[0])
        assert 0.0 <= score <= 1.0
        print("[PASS] BucketManager numeric tag safety & list_all")

        # 2) Date layer: explicit date takes precedence over relative word '今天'
        parsed = date_layer.parse_date_filter("今天突然想起4月12号给小绿取名的事")
        assert parsed and parsed["date"].endswith("-04-12"), f"unexpected date parse: {parsed}"
        date_layer.configure(index_dir=index_dir)
        filtered = date_layer.apply_date_filter(cards, "4月12号阳台")
        assert filtered["applied"] is True and not filtered["fallback"]
        assert "balcony_garden_2026" in filtered["groups"]
        print("[PASS] date_layer explicit date precedence + event group match")

        # 3) RecallGate: prefilter skips short greetings; force-keyword passes
        gate = RecallGate(cfg)
        g_skip = await gate.analyze("早安呀")
        assert g_skip and g_skip["need_search"] is False and g_skip["source"] == "prefilter"
        g_force = await gate.analyze("还记得上次阳台的小绿吗")
        assert g_force and g_force["need_search"] is True and g_force["source"] == "local_force"
        print("[PASS] RecallGate prefilter + explicit recall force-pass")

        # 4) FTS5 index build + search
        fts_index.configure(state_dir=state_dir)
        rebuilt = fts_index.ensure_fresh(cards, force=True)
        assert rebuilt is True
        hits = fts_index.search("琴叶榕 小绿")
        assert hits, "expected FTS5 hit for balcony plant"
        print("[PASS] fts_index build + search hits:", len(hits))

        # 5) Full HTTP/ASGI endpoints via server.py (if mcp/httpx installed)
        try:
            import httpx
            import server as engine_server

            app = engine_server.mcp.streamable_http_app()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r_health = await client.get("/health")
                assert r_health.status_code == 200 and r_health.json()["status"] == "ok"

                r_inject = await client.get("/inject", params={"q": "阳台 琴叶榕 小绿", "raw_q": "4月12号阳台给小绿取名", "debug": "1"})
                assert r_inject.status_code == 200
                data_inj = r_inject.json()
                assert any(c["id"].startswith("signpost:") for c in data_inj["relevant"]), "expected signpost card"
                assert any("小绿" in c["content"] for c in data_inj["relevant"]), "expected balcony card"

                r_expand = await client.get(
                    "/inject",
                    params={"q": "继续说说", "expand": "balcony_garden_2026", "expand_offset": "0", "debug": "1"},
                )
                assert r_expand.status_code == 200
                assert any(c.get("seq") == 14 for c in r_expand.json()["expanded"]), "expected expanded seq=14 card"

                new_body = "周六傍晚在阳台泡了一壶桂花乌龙茶，风很轻，记下这一段用来验证只追加写入与完全相同防重。"
                r_hold1 = await client.post("/api/hold", json={"content": new_body, "tags": "测试,茶", "allow_resurface": True})
                assert r_hold1.status_code == 200 and "新建→" in r_hold1.json()["result"]

                r_hold2 = await client.post("/api/hold", json={"content": new_body, "tags": "测试,茶"})
                assert r_hold2.status_code == 200 and "已存过→" in r_hold2.json()["result"]

            print("[PASS] ASGI /health, /inject (signpost + RRF), /inject?expand, /api/hold (append-only + exact dedup)")
        except ImportError as exc:
            print(f"[SKIP] ASGI test skipped (optional runtime dep missing in current env): {exc}")

        print("ALL ENGINE MOCK TESTS PASSED")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_tests())

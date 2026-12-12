"""Verdigris Memory Engine (server.py).

Lightweight, model-agnostic long-term episodic memory retrieval & storage backend
designed for low-resource personal servers (2C4G, zero local model inference).

Derived in part from Ombre-Brain (MIT License).

Core capabilities:
  - Append-only Markdown + YAML frontmatter storage (never auto-merges or rewrites prose)
  - Two-stage recall gate (local prefilter + explicit recall force-pass + lightweight LLM)
  - Three-way hybrid RRF retrieval (literal topic + embedding + SQLite FTS5 BM25)
  - Date index filtering & event-group (storyline) progressive signpost + [展开:group] expansion
  - Decoupled low-frequency resurface (48h lock + seasonal & cold-card gentle boost)
  - Exposes 2 MCP tools (hold / trace) + REST endpoints (/inject, /api/hold, /api/trace, /api/cards)
"""

from __future__ import annotations

import asyncio
import json as _json_lib
import logging
import os
import random
import re
import sys
import tempfile
import threading
import time
from datetime import datetime
from typing import Any

ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))
if ENGINE_DIR not in sys.path:
    sys.path.insert(0, ENGINE_DIR)

from mcp.server.fastmcp import FastMCP

from auto_tagger import AutoTagger
from bucket_manager import BucketManager
import build_date_index
import date_layer
from embedding_engine import EmbeddingEngine
import fts_index
from recall_gate import RecallGate
from utils import load_config, setup_logging, strip_wikilinks

# --- Load config & init logging ---
config = load_config()
setup_logging(config.get("log_level", "INFO"))
logger = logging.getLogger("verdigris.engine")

SERVER_HOST = str((config.get("server") or {}).get("host") or "127.0.0.1")
SERVER_PORT = int((config.get("server") or {}).get("port") or 8000)

STORAGE_CFG = config.get("storage") or {}
STATE_DIR = STORAGE_CFG["state_dir"]
INDEX_DIR = STORAGE_CFG["derived_index_dir"]
INDEX_INPUTS_DIR = STORAGE_CFG["index_inputs_dir"]
CARDS_DIR = STORAGE_CFG["cards_dir"]

# Configure derived index modules
fts_index.configure(
    state_dir=STATE_DIR,
    custom_words=(config.get("fts") or {}).get("custom_words") or [],
)
date_layer.configure(index_dir=INDEX_DIR)

# --- Initialize core components ---
embedding_engine = EmbeddingEngine(config)
bucket_mgr = BucketManager(config, embedding_engine=embedding_engine)
auto_tagger = AutoTagger(config)
recall_gate = RecallGate(config)

RETRIEVAL_CFG = config.get("retrieval") or {}
RESURFACE_CFG = config.get("resurface") or {}
WRITE_CFG = config.get("write_policy") or {}

_MOOD_SUPPRESS_TAGS = {
    str(t).strip()
    for t in (RETRIEVAL_CFG.get("mood_filter_tags_when_low_or_angry") or ["甜蜜", "日常调情"])
    if str(t).strip()
}

_GENERIC_TRIGGER_TERMS = {
    str(t).strip()
    for t in (
        RETRIEVAL_CFG.get("generic_signpost_stop_tags")
        or ["日常", "记录", "测试", "共识", "情绪", "沟通", "记忆库", "未分类"]
    )
    if str(t).strip()
}

_RESURFACE_STATE_PATH = os.path.join(STATE_DIR, "resurface.json")
_RESURFACE_THREAD_LOCK = threading.Lock()


def _is_mood_suppressed_bucket(bucket: dict[str, Any]) -> bool:
    try:
        tags = (bucket.get("metadata") or {}).get("tags") or []
        if isinstance(tags, str):
            tags = re.split(r"[,，]", tags)
        return any(str(t).strip() in _MOOD_SUPPRESS_TAGS for t in tags)
    except Exception:
        return False


def _allow_resurface(meta: dict[str, Any]) -> bool:
    if "allow_resurface" in meta:
        return meta["allow_resurface"] is True
    tags = meta.get("tags") or []
    if isinstance(tags, str):
        tags = tags.replace("，", ",").split(",")
    tags = [str(t).strip().lstrip("#") for t in tags]
    deny = tuple(RESURFACE_CFG.get("deny_tags") or ())
    if deny and any(word in tag for tag in tags for word in deny):
        return False
    return True


def _pick_resurface(
    candidates: list[dict[str, Any]],
    excluded: set[str],
    cfg: dict[str, Any],
    now_ts: float,
) -> dict[str, Any] | None:
    """Pick one eligible card for decoupled resurface under a 48h cooldown lock."""
    path = _RESURFACE_STATE_PATH
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)

    with _RESURFACE_THREAD_LOCK:
        lock_file = open(path + ".lock", "a", encoding="utf-8")
        try:
            try:
                import fcntl  # POSIX cross-process lock

                fcntl.flock(lock_file, fcntl.LOCK_EX)
            except ImportError:
                pass

            try:
                with open(path, encoding="utf-8") as fh:
                    state = _json_lib.load(fh)
            except (FileNotFoundError, ValueError):
                state = {}

            cooldown = max(48.0, float(cfg.get("cooldown_hours", 48))) * 3600.0
            last = float(state.get("last_ts") or 0.0)
            if now_ts < max(last + cooldown, float(state.get("next_ts") or 0.0)):
                return None

            exclude_n = int(cfg.get("exclude_recent_count", 20))
            recent = list(state.get("recent_ids") or [])[-exclude_n:]
            skip = set(recent) | excluded
            now = datetime.fromtimestamp(now_ts)
            min_age_days = int(cfg.get("min_age_days", 30))
            cold_boost_enabled = bool(cfg.get("cold_card_light_boost", True))

            pool: list[dict[str, Any]] = []
            weights: list[float] = []
            for card in candidates:
                m = card.get("metadata") or {}
                if card["id"] in skip or not _allow_resurface(m):
                    continue
                date_raw = m.get("event_date") or m.get("created") or ""
                try:
                    created = datetime.fromisoformat(str(date_raw)[:10])
                except ValueError:
                    continue
                if (now - created).days < min_age_days:
                    continue
                weight = 2.0 if created.month == now.month else 1.0
                if cold_boost_enabled:
                    act = float(m.get("activation_count") or 0)
                    if act <= 1:
                        weight *= 1.3
                pool.append(card)
                weights.append(weight)

            if not pool:
                return None

            card = random.choices(pool, weights=weights, k=1)[0]
            state.update(
                last_ts=now_ts,
                next_ts=now_ts + cooldown + random.uniform(0, 48.0 * 3600.0),
                recent_ids=(recent + [card["id"]])[-exclude_n:],
            )
            tmp = None
            try:
                with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, encoding="utf-8") as fh:
                    tmp = fh.name
                    _json_lib.dump(state, fh, ensure_ascii=False, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            finally:
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)
            return {**card, "metadata": {**card["metadata"], "_resurface": True}}
        finally:
            lock_file.close()


def _maybe_resurface(
    params: Any,
    gate: dict[str, Any] | None,
    date_info: dict[str, Any] | None,
    relevant: list[Any],
    candidates: list[dict[str, Any]],
    cfg: dict[str, Any],
) -> dict[str, Any] | None:
    if not cfg.get("enabled", True) or not str(params.get("q", "")).strip():
        return None
    req_mood = str(cfg.get("require_mood", "normal"))
    if not gate or gate.get("mood") != req_mood or (date_info or {}).get("reasons"):
        return None
    if int(params.get("max", "3")) <= 0 or gate.get("date_filter"):
        return None
    prob = float(cfg.get("trigger_probability", 0.50))
    if random.random() > prob:
        return None
    excluded = {b["id"] for b, _ in relevant if isinstance(b, dict) and b.get("id")}
    return _pick_resurface(candidates, excluded, cfg, time.time())


async def _refresh_card_embedding(bucket_id: str, content: str) -> None:
    try:
        if embedding_engine and getattr(embedding_engine, "enabled", False):
            ok = await embedding_engine.generate_and_store(bucket_id, content)
            if not ok:
                logger.warning("Re-embed after edit returned False: %s", bucket_id)
    except Exception as exc:
        logger.warning("Re-embed after edit failed for %s: %s", bucket_id, exc)


def _build_seq_bucket_map(all_buckets: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    by_seq: dict[int, dict[str, Any]] = {}
    for b in all_buckets or []:
        try:
            seq = int((b.get("metadata") or {}).get("seq"))
        except (TypeError, ValueError):
            continue
        by_seq[seq] = b
    return by_seq


def _build_group_trigger_terms(
    groups: dict[str, Any],
    by_seq: dict[int, dict[str, Any]],
) -> dict[str, list[str]]:
    terms_by_group: dict[str, list[str]] = {}
    for gname, g in (groups or {}).items():
        terms: set[str] = set()
        for alias in (g.get("aliases") or []):
            alias_s = str(alias).strip()
            if 2 <= len(alias_s) <= 16:
                terms.add(alias_s)
        for seq in (g.get("member_seqs") or []):
            try:
                b = by_seq.get(int(seq))
            except (TypeError, ValueError):
                continue
            if not b:
                continue
            meta = b.get("metadata") or {}
            nm = str(meta.get("name") or "").strip()
            if 2 <= len(nm) <= 10 and not any(ch.isdigit() or ch.isspace() for ch in nm):
                terms.add(nm)
            for tag in (meta.get("tags") or []):
                tag_s = str(tag).strip().lstrip("#")
                if 2 <= len(tag_s) <= 10 and tag_s not in _GENERIC_TRIGGER_TERMS:
                    terms.add(tag_s)
        terms_by_group[str(gname)] = sorted(terms, key=len, reverse=True)
    return terms_by_group


def _match_group_by_keywords(text: str, terms_by_group: dict[str, list[str]]) -> str | None:
    if not text:
        return None
    best: tuple[int, str] | None = None
    for gname, terms in terms_by_group.items():
        for term in terms:
            if term and term in text:
                if best is None or len(term) > best[0]:
                    best = (len(term), gname)
                break
    return best[1] if best else None


# --- Create MCP server instance ---
mcp = FastMCP("Verdigris Engine", host=SERVER_HOST, port=SERVER_PORT)


# =============================================================
# Health & Status endpoints
# =============================================================

@mcp.custom_route("/health", methods=["GET"])
async def health_check(request):
    from starlette.responses import JSONResponse

    try:
        stats = await bucket_mgr.get_stats()
        return JSONResponse({
            "status": "ok",
            "service": "verdigris-engine",
            "cards": stats["permanent_count"] + stats["dynamic_count"],
            "embedding_enabled": embedding_engine.enabled,
            "recall_gate_enabled": recall_gate.enabled,
        })
    except Exception as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)


@mcp.custom_route("/api/status", methods=["GET"])
async def api_system_status(request):
    from starlette.responses import JSONResponse

    try:
        stats = await bucket_mgr.get_stats()
        return JSONResponse({
            "service": "verdigris-engine",
            "embedding_enabled": embedding_engine.enabled,
            "recall_gate_enabled": recall_gate.enabled,
            "cards": {
                "permanent": stats.get("permanent_count", 0),
                "dynamic": stats.get("dynamic_count", 0),
                "archive": stats.get("archive_count", 0),
                "total": stats.get("permanent_count", 0) + stats.get("dynamic_count", 0),
            },
        })
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@mcp.custom_route("/api/rebuild-index", methods=["POST"])
async def api_rebuild_index(request):
    """Rebuild derived FTS5 + date_index.json + groups.json from Markdown cards."""
    from starlette.responses import JSONResponse

    try:
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        groups_yaml = body.get("groups_yaml") or os.path.join(INDEX_INPUTS_DIR, "event-groups.yaml")
        if not os.path.exists(groups_yaml):
            groups_yaml = None
        date_summary = build_date_index.build_index(CARDS_DIR, INDEX_DIR, groups_yaml)
        all_buckets = await bucket_mgr.list_all(include_archive=False)
        fts_rebuilt = fts_index.ensure_fresh(all_buckets, force=True)
        return JSONResponse({"ok": True, "fts_rebuilt": fts_rebuilt, **date_summary})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


# =============================================================
# /inject — Core gateway memory retrieval endpoint
# =============================================================

@mcp.custom_route("/inject", methods=["GET"])
async def inject_endpoint(request):
    """Return top-N relevant cards by 3-way RRF fusion + optional signpost / resurface / expand."""
    from starlette.responses import JSONResponse

    query = request.query_params.get("q", "")
    raw_q_param = request.query_params.get("raw_q", "").strip()
    expand_q = request.query_params.get("expand", "").strip()

    default_max = int(RETRIEVAL_CFG.get("max_cards", 3))
    default_floor = float(RETRIEVAL_CFG.get("score_threshold", 0.60))
    rrf_k = int(RETRIEVAL_CFG.get("rrf_k", 60))
    date_boost = float(RETRIEVAL_CFG.get("date_boost", 0.12))
    title_boost = float(RETRIEVAL_CFG.get("title_exact_boost", 0.40))

    try:
        max_results = int(request.query_params.get("max", str(default_max)))
    except ValueError:
        max_results = default_max
    max_results = min(max_results, 10)
    try:
        min_score = float(request.query_params.get("min_score", "0"))
    except ValueError:
        min_score = 0.0

    rel_floor = max(min_score, default_floor)
    eff_max = min(max_results, default_max)

    try:
        all_buckets = await bucket_mgr.list_all(include_archive=False)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)

    by_seq_all = _build_seq_bucket_map(all_buckets)
    groups_all: dict[str, Any] = {}
    try:
        groups_all = (date_layer.load_catalog() or {}).get("groups") or {}
    except Exception:
        groups_all = {}
    terms_by_group = _build_group_trigger_terms(groups_all, by_seq_all)
    seq_to_group: dict[int, str] = {}
    for gname, gdef in groups_all.items():
        for seq_val in ((gdef or {}).get("member_seqs") or []):
            try:
                seq_to_group[int(seq_val)] = gname
            except (TypeError, ValueError):
                continue

    candidates = [
        b for b in all_buckets
        if not (b.get("metadata") or {}).get("resolved", False)
        and not (b.get("metadata") or {}).get("digested", False)
    ]

    # Step 1: Date layer narrowing
    date_info = None
    scoring_pool = candidates
    date_query = raw_q_param or query
    if date_query.strip():
        try:
            date_info = date_layer.apply_date_filter(candidates, date_query)
            scoring_pool = date_info["cards"]
        except Exception as exc:
            date_info = None
            scoring_pool = candidates
            logger.warning("[inject] date layer failed, using full pool: %s", exc)

    # Step 2: Two-stage recall gate
    gate = None
    gate_q = ""
    resurf_debug = None
    fts_hits: dict[str, float] = {}
    fts_debug = None
    semantic_status = "disabled"
    semantic_error = None
    ctx_text = request.query_params.get("ctx", "").strip()[:1200]

    try:
        if recall_gate is not None:
            gate = await recall_gate.analyze(date_query, ctx_text)
            if gate and len(date_query.strip()) > 12:
                kws = [str(k).strip() for k in (gate.get("keywords") or []) if str(k).strip()]
                if kws:
                    gate_q = " ".join(kws)[:120]
                elif gate.get("topic"):
                    gate_q = gate["topic"].strip()
    except Exception as exc:
        gate = None
        logger.warning("[inject] recall gate failed, fallback to raw query: %s", exc)

    gate_mood = (gate or {}).get("mood") or "normal"
    gate_skip = bool(gate and gate.get("need_search") is False and gate_mood == "normal")

    # Step 3: Mood-aware tag filtering (only suppress sweet/flirty tags when user is low/angry)
    mood_dropped = 0
    if gate_mood in ("low", "angry"):
        before_n = len(scoring_pool)
        scoring_pool = [b for b in scoring_pool if not _is_mood_suppressed_bucket(b)]
        mood_dropped = before_n - len(scoring_pool)

    # Step 4: Three-way hybrid RRF retrieval (literal topic + embedding + SQLite FTS5)
    relevant: list[tuple[dict[str, Any], float | None]] = []
    pool_total = len(candidates)
    pool_debug: list[dict[str, Any]] = []

    if gate_skip:
        relevant = []
    elif query and query.strip():
        emb_query = raw_q_param if raw_q_param else query.strip()
        embedding_scores: dict[str, float] = {}

        try:
            # Ensure initial index exists on first run, otherwise refresh asynchronously
            if not os.path.exists(fts_index._db_path):
                fts_index.ensure_fresh(all_buckets)
            else:
                fts_index.maybe_refresh(all_buckets)
            fts_q = gate_q or emb_query
            fts_hits = fts_index.search(fts_q, limit=300)
            fts_debug = {"hits": len(fts_hits), "query": fts_q[:40]}
        except Exception as exc:
            fts_hits = {}
            logger.warning("[inject] FTS5 search failed, skip: %s", exc)

        if bucket_mgr.embedding_engine and bucket_mgr.embedding_engine.enabled:
            semantic_status = "failed"
            try:
                emb_results = await bucket_mgr.embedding_engine.search_similar(emb_query, top_k=100)
                for bucket_id, sim in emb_results:
                    embedding_scores[bucket_id] = sim
                if not embedding_scores:
                    semantic_error = "empty_results"
                elif not any(v > 0 for v in embedding_scores.values()):
                    semantic_error = "all_zero_scores"
                else:
                    semantic_status = "ok"
            except Exception as exc:
                semantic_error = str(exc)
                logger.warning("[inject] embedding search failed, using topic+FTS: %s", exc)

        # Normalize RRF denominator by active channels so offline (no-embedding) mode still scales 0..1 cleanly
        active_channels = 2.0 + (1.0 if semantic_status == "ok" else 0.0)
        rrf_max = active_channels / (rrf_k + 1.0)

        raw_rows = [
            (
                b,
                bucket_mgr._calc_topic_score(query, b),
                embedding_scores.get(b["id"], 0.0),
                fts_hits.get(b["id"], 0.0),
            )
            for b in scoring_pool
        ]
        rank_topic = {
            r[0]["id"]: i + 1
            for i, r in enumerate(sorted(raw_rows, key=lambda x: x[1], reverse=True))
            if r[1] > 0.25
        }
        rank_emb = {
            r[0]["id"]: i + 1
            for i, r in enumerate(sorted([r for r in raw_rows if r[2] > 0], key=lambda x: x[2], reverse=True))
        }
        rank_fts = {
            r[0]["id"]: i + 1
            for i, r in enumerate(sorted([r for r in raw_rows if r[3] > 0], key=lambda x: x[3], reverse=True))
        }

        scored: list[tuple[dict[str, Any], float]] = []
        date_reasons = (date_info or {}).get("reasons") or {}
        for b, _ts, _es, _fsv in raw_rows:
            bid = b["id"]
            rrf = 0.0
            if bid in rank_topic:
                rrf += 1.0 / (rrf_k + rank_topic[bid])
            if bid in rank_emb:
                rrf += 1.0 / (rrf_k + rank_emb[bid])
            if bid in rank_fts:
                rrf += 1.0 / (rrf_k + rank_fts[bid])
            combined = (rrf / rrf_max) if rrf_max > 0 else 0.0
            reason = date_reasons.get((b.get("metadata") or {}).get("seq"))
            if reason in ("verified_date", "event_group"):
                combined = min(1.0, combined + date_boost)
            scored.append((b, combined))

        if raw_q_param:
            for idx in range(len(scored)):
                b, s = scored[idx]
                name = str((b.get("metadata") or {}).get("name") or "").strip()
                if name and len(name) >= 4 and name in raw_q_param:
                    scored[idx] = (b, min(1.0, s + title_boost))

        scored.sort(key=lambda x: x[1], reverse=True)

        for b, s in scored:
            if len(relevant) >= eff_max:
                break
            reason = date_reasons.get((b.get("metadata") or {}).get("seq"))
            if reason in ("verified_date", "event_group") or s >= rel_floor:
                relevant.append((b, s))

        picked_ids = {b["id"] for b, _ in relevant}

        # Step 5A: Date-triggered event-group signpost
        try:
            gdetails = (date_info or {}).get("group_details") or {}
            if gdetails and relevant:
                kept, heads, handled = [], [], set()
                for gname, gdef in gdetails.items():
                    sp = (gdef.get("signpost") or "").strip()
                    if not sp:
                        continue
                    members = set(gdef.get("member_seqs") or [])
                    rep = gdef.get("signpost_seq") or gdef.get("anchor_seq")
                    handled |= members
                    best = next(
                        ((b2, s2) for b2, s2 in relevant if (b2.get("metadata") or {}).get("seq") == rep),
                        None,
                    )
                    if best is None:
                        best = next(
                            ((b2, s2) for b2, s2 in relevant if (b2.get("metadata") or {}).get("seq") in members),
                            None,
                        )
                    heads.append(
                        (
                            {
                                "id": "signpost:" + str(gname),
                                "content": sp + "\n\n（存档标号：" + str(gname) + "）",
                                "metadata": {"name": "故事线·" + str(gname), "seq": 0},
                            },
                            1.0,
                        )
                    )
                    if best is not None:
                        kept.append(best)
                if handled:
                    for item in relevant:
                        if (item[0].get("metadata") or {}).get("seq") not in handled:
                            kept.append(item)
                    relevant = heads + kept
        except Exception as exc:
            logger.warning("[inject] date signpost failed, skip: %s", exc)

        pool_total = len(scored)
        for idx, (b, s) in enumerate(scored[:12]):
            m = b.get("metadata") or {}
            r_date = date_reasons.get(m.get("seq"))
            if b["id"] in picked_ids:
                cut = "selected_date" if r_date in ("verified_date", "event_group") else "selected"
            elif r_date in ("verified_date", "event_group"):
                cut = "outranked"
            elif s < min_score:
                cut = "below_min_score"
            elif s < default_floor:
                cut = "below_relevance_floor"
            else:
                cut = "outranked"
            pool_debug.append({
                "id": b["id"],
                "name": str(m.get("name") or "")[:40],
                "score": round(s, 4),
                "rank": idx + 1,
                "cut": cut,
                "date_reason": r_date,
            })
    else:
        candidates.sort(key=lambda b: str((b.get("metadata") or {}).get("created") or ""), reverse=True)
        relevant = [(b, None) for b in candidates[:eff_max]]

    # Step 6: Decoupled low-frequency resurface (independent of recall gate)
    try:
        flash = _maybe_resurface(request.query_params, gate, date_info, relevant, candidates, RESURFACE_CFG)
        if flash:
            relevant.append((flash, None))
            resurf_debug = {"id": flash["id"]}
    except Exception as exc:
        logger.warning("[inject] resurface skipped: %s", exc)

    # Step 5B: Keyword / semantic event-group signpost trigger (max 1 signpost per turn)
    signpost_debug = None
    try:
        existing_ids = {b["id"] for b, _ in relevant if isinstance(b, dict) and b.get("id")}
        has_signpost = any(str(x).startswith("signpost:") for x in existing_ids)
        trigger_g = None
        trigger_src = None
        if groups_all and not has_signpost:
            kw_text = (raw_q_param or query or "").strip()
            kw_g = _match_group_by_keywords(kw_text, terms_by_group)
            if kw_g:
                trigger_g, trigger_src = kw_g, "keyword"
            else:
                counts: dict[str, int] = {}
                for b, _ in relevant:
                    try:
                        seq_i = int((b.get("metadata") or {}).get("seq"))
                    except (TypeError, ValueError):
                        continue
                    gn = seq_to_group.get(seq_i)
                    if gn:
                        counts[gn] = counts.get(gn, 0) + 1
                cands = sorted(((c, g) for g, c in counts.items() if c >= 2), reverse=True)
                if cands:
                    trigger_g, trigger_src = cands[0][1], "semantic"
        if trigger_g:
            gdef = groups_all.get(trigger_g) or {}
            sp = (gdef.get("signpost") or "").strip()
            if sp:
                head = {
                    "id": "signpost:" + str(trigger_g),
                    "content": sp + "\n\n（存档标号：" + str(trigger_g) + "）",
                    "metadata": {"name": "故事线·" + str(trigger_g), "seq": 0},
                }
                try:
                    rep = int(gdef.get("signpost_seq") or gdef.get("anchor_seq") or 0)
                except (TypeError, ValueError):
                    rep = 0
                has_member = any(
                    (b.get("metadata") or {}).get("seq") == rep
                    or seq_to_group.get((b.get("metadata") or {}).get("seq")) == trigger_g
                    for b, _ in relevant
                )
                if not has_member and rep and rep in by_seq_all:
                    relevant = [(head, 1.0), (by_seq_all[rep], 1.0)] + list(relevant)
                else:
                    relevant = [(head, 1.0)] + list(relevant)
                if len(relevant) > 4:
                    relevant = relevant[:4]
                signpost_debug = {"group": trigger_g, "source": trigger_src}
    except Exception as exc:
        logger.warning("[inject] keyword/semantic signpost failed, skip: %s", exc)

    def _fmt(b: dict[str, Any], score: float | None = None) -> dict[str, Any]:
        meta = b.get("metadata") or {}
        content = b.get("content") or ""
        name = str(meta.get("name") or "")
        seq_val = meta.get("seq")
        date_str = ""

        if isinstance(seq_val, int) and seq_val > 0:
            try:
                date_str = date_layer.primary_date(seq_val) or ""
            except Exception:
                date_str = ""

        if not date_str:
            ev = meta.get("event_date") or meta.get("created") or ""
            m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", str(ev))
            if m_iso:
                date_str = m_iso.group(1)

        if date_str and not content.startswith("[记录于"):
            content = f"[记录于{date_str}]\n" + content
        if len(content) > 2000:
            content = content[:2000] + "…"

        out: dict[str, Any] = {
            "id": b["id"],
            "name": name or b["id"],
            "content": content,
            "domain": meta.get("domain", []),
            "tags": meta.get("tags", []),
            "created_at": str(meta.get("created") or ""),
            "seq": int(seq_val) if isinstance(seq_val, int) else 0,
        }
        if score is not None:
            out["score"] = round(score, 4)
        if meta.get("_resurface"):
            out["resurface"] = True
        return out

    # Step 7: Progressive expansion ([展开:group_id])
    expanded_cards: list[dict[str, Any]] = []
    expand_debug = None
    if expand_q:
        try:
            expand_offset = max(0, int(request.query_params.get("expand_offset", "0") or 0))
        except (TypeError, ValueError):
            expand_offset = 0
        try:
            expand_limit = max(1, min(3, int(request.query_params.get("expand_limit", "3") or 3)))
        except (TypeError, ValueError):
            expand_limit = 3
        try:
            ql = expand_q.lower()
            matched_gname = None
            for gname in groups_all:
                if str(gname).lower() == ql:
                    matched_gname = gname
                    break
            if matched_gname is None:
                cands_g = []
                for gname, gdef in groups_all.items():
                    gl = str(gname).lower()
                    sp_txt = str((gdef or {}).get("signpost") or "")
                    title_txt = str((gdef or {}).get("title") or "")
                    if ql in gl or gl in ql or expand_q in sp_txt or expand_q in title_txt:
                        rng = (gdef or {}).get("range") or [""]
                        cands_g.append((str(rng[0] if rng else ""), gname))
                if cands_g:
                    cands_g.sort(reverse=True)
                    matched_gname = cands_g[0][1]

            expand_debug = {
                "query": expand_q[:40],
                "group": matched_gname,
                "offset": expand_offset,
                "count": 0,
            }
            if matched_gname is not None:
                gdef = groups_all.get(matched_gname) or {}
                try:
                    rep_seq = int(gdef.get("signpost_seq") or gdef.get("anchor_seq") or 0)
                except (TypeError, ValueError):
                    rep_seq = 0
                members_s = {
                    int(s) for s in (gdef.get("member_seqs") or [])
                    if str(s).isdigit()
                }
                ordered = sorted(s for s in members_s if s != rep_seq)
                chosen = ordered[expand_offset : expand_offset + expand_limit]
                seen_ids = {b["id"] for b, _ in relevant if isinstance(b, dict) and b.get("id")}
                expanded_cards = [
                    by_seq_all[s] for s in chosen
                    if s in by_seq_all and by_seq_all[s]["id"] not in seen_ids
                ]
                expand_debug["count"] = len(expanded_cards)
                expand_debug["members"] = len(ordered)
                expand_debug["chosen"] = chosen
        except Exception as exc:
            logger.warning("[inject] expand failed, skip: %s", exc)
            expanded_cards = []

    expanded_payload = []
    for card in expanded_cards:
        row = _fmt(card)
        row["expand"] = True
        row["group"] = (expand_debug or {}).get("group")
        expanded_payload.append(row)

    payload: dict[str, Any] = {
        "pinned": [],
        "relevant": [_fmt(b, s) for b, s in relevant],
        "recent": [],
        "expanded": expanded_payload,
    }

    if request.query_params.get("debug") == "1":
        date_debug = None
        if date_info is not None:
            reason_counts: dict[str, int] = {}
            for r in (date_info.get("reasons") or {}).values():
                reason_counts[r] = reason_counts.get(r, 0) + 1
            date_debug = {
                "applied": date_info.get("applied", False),
                "reason": date_info.get("reason"),
                "fallback": date_info.get("fallback", False),
                "date_filter": date_info.get("date_filter"),
                "context": date_info.get("context"),
                "groups": date_info.get("groups"),
                "pool_before": date_info.get("pool_before"),
                "pool_after": date_info.get("pool_after"),
                "reason_counts": reason_counts,
            }
        payload["debug"] = {
            "candidate_total": pool_total,
            "min_score": min_score,
            "max_results": max_results,
            "count_policy": {
                "max_relevant": eff_max,
                "relevance_floor": rel_floor,
                "date_exempt": bool(date_info and date_info.get("applied")),
            },
            "semantic_status": semantic_status,
            "semantic_error": semantic_error,
            "gate": gate,
            "mood": gate_mood,
            "mood_suppressed": mood_dropped,
            "search_query": gate_q or None,
            "fts": fts_debug,
            "resurface": resurf_debug,
            "expand": expand_debug,
            "signpost_trigger": signpost_debug,
            "pool": pool_debug,
            "date_layer": date_debug,
        }

    return JSONResponse(payload)


# =============================================================
# MCP Tools (hold / trace) + REST CRUD endpoints
# =============================================================

@mcp.tool()
async def hold(
    content: str,
    tags: str = "",
    allow_resurface: bool | None = None,
) -> str:
    """Append-only memory write. Never auto-merges or rewrites existing cards.
    If a similar card exists, returns an advisory note while leaving existing cards untouched.
    """
    if not content or not content.strip():
        return "内容为空，无法存储。"

    extra_tags = [t.strip() for t in re.split(r"[,，]", tags) if t.strip()]
    analysis = await auto_tagger.analyze(content)
    domain = analysis.get("domain") or ["未分类"]
    auto_tags = analysis.get("tags") or []
    suggested_name = analysis.get("suggested_name") or ""
    all_tags = list(dict.fromkeys(auto_tags + extra_tags))

    advisory_threshold = float(WRITE_CFG.get("similarity_advisory_threshold", 0.75)) * 100.0
    similar_name = ""
    try:
        existing = await bucket_mgr.search(content, limit=5, domain_filter=domain or None)
        target_body = content.strip()
        for cand in existing or []:
            cid = cand.get("id") or (cand.get("metadata") or {}).get("id")
            if not cid:
                continue
            dup = await bucket_mgr.get(cid)
            if dup and (dup.get("content") or "").strip() == target_body:
                dup_name = (cand.get("metadata") or {}).get("name") or cid
                return f"已存过→{dup_name} {','.join(domain)}（未重复新建）"
        if existing and existing[0].get("score", 0.0) > advisory_threshold:
            similar_name = (existing[0].get("metadata") or {}).get("name") or existing[0]["id"]
    except Exception as exc:
        logger.warning("Similarity advisory check failed, continuing append: %s", exc)

    bad_name_words = ("失败", "错误", "异常", "timeout", "error", "Error", "报错")
    if suggested_name and any(w in suggested_name for w in bad_name_words):
        fallback_name = content.strip().lstrip("[").split("]", 1)[-1].strip()[:12]
        suggested_name = fallback_name or suggested_name

    bucket_id = await bucket_mgr.create(
        content=content.strip(),
        tags=all_tags,
        domain=domain,
        name=suggested_name or None,
        allow_resurface=allow_resurface,
    )
    try:
        await embedding_engine.generate_and_store(bucket_id, content.strip())
    except Exception:
        pass

    note = f"｜略像《{similar_name}》（未合并）" if similar_name else ""
    return f"新建→{suggested_name or bucket_id} {','.join(domain)}{note}"


@mcp.tool()
async def trace(
    bucket_id: str,
    name: str = "",
    domain: str = "",
    tags: str = "",
    resolved: int = -1,
    digested: int = -1,
    seq: int = -1,
    content: str = "",
    allow_resurface: str = "",
    delete: bool = False,
    unarchive: bool = False,
) -> str:
    """Update card metadata/content, unarchive, or delete a non-protected card."""
    if not bucket_id or not bucket_id.strip():
        return "请提供有效的 bucket_id。"

    if delete:
        bucket = await bucket_mgr.get(bucket_id)
        if bucket and (bucket.get("metadata") or {}).get("protected"):
            return f"禁止删除受保护记忆卡: {bucket_id}"
        ok = await bucket_mgr.delete(bucket_id)
        if ok:
            embedding_engine.delete_embedding(bucket_id)
        return f"已删除记忆卡: {bucket_id}" if ok else f"未找到记忆卡: {bucket_id}"

    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return f"未找到记忆卡: {bucket_id}"

    if unarchive:
        if (bucket.get("metadata") or {}).get("type") == "archived":
            ok = await bucket_mgr.unarchive(bucket_id)
            return f"已取消归档: {bucket_id}" if ok else f"取消归档失败: {bucket_id}"
        return f"该卡不在归档区: {bucket_id}"

    updates: dict[str, Any] = {}
    if name:
        updates["name"] = name
    if domain:
        updates["domain"] = [d.strip() for d in re.split(r"[,，]", domain) if d.strip()]
    if tags:
        updates["tags"] = [t.strip() for t in re.split(r"[,，]", tags) if t.strip()]
    if resolved in (0, 1):
        updates["resolved"] = bool(resolved)
    if digested in (0, 1):
        updates["digested"] = bool(digested)
    if seq >= 0:
        updates["seq"] = seq
    if content:
        updates["content"] = content
    if allow_resurface.lower() in ("true", "1", "yes"):
        updates["allow_resurface"] = True
    elif allow_resurface.lower() in ("false", "0", "no"):
        updates["allow_resurface"] = False

    if not updates:
        return "没有任何字段需要修改。"

    ok = await bucket_mgr.update(bucket_id, **updates)
    if not ok:
        return f"修改失败: {bucket_id}"

    if "content" in updates:
        await _refresh_card_embedding(bucket_id, updates["content"])

    changed = ", ".join(k for k in updates.keys())
    return f"已修改记忆卡 {bucket_id}: {changed}"


@mcp.custom_route("/api/hold", methods=["POST"])
async def api_hold(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    content_text = str(body.get("content") or "").strip()
    if not content_text:
        return JSONResponse({"error": "content is empty"}, status_code=400)
    if "allow_resurface" in body and type(body["allow_resurface"]) is not bool:
        return JSONResponse({"error": "allow_resurface must be boolean"}, status_code=400)
    tags = body.get("tags") or ""
    if isinstance(tags, list):
        tags = ",".join(str(t) for t in tags)
    try:
        result = await hold(
            content=content_text,
            tags=str(tags),
            allow_resurface=body.get("allow_resurface"),
        )
        return JSONResponse({"message": "ok", "result": result})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@mcp.custom_route("/api/trace", methods=["POST"])
async def api_trace(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    bucket_id = str(body.get("bucket_id") or "").strip()
    if not bucket_id:
        return JSONResponse({"error": "missing bucket_id"}, status_code=400)

    if body.get("unarchive"):
        ok = await bucket_mgr.unarchive(bucket_id)
        return JSONResponse(
            {"message": "unarchived", "id": bucket_id} if ok else {"error": "not found"},
            status_code=200 if ok else 404,
        )

    if "allow_resurface" in body and type(body["allow_resurface"]) is not bool:
        return JSONResponse({"error": "allow_resurface must be boolean"}, status_code=400)

    update_kwargs: dict[str, Any] = {}
    for key in ("allow_resurface", "content", "name", "tags", "domain", "summary", "keywords", "event_date"):
        if key in body:
            update_kwargs[key] = body[key]
    if "resolved" in body:
        update_kwargs["resolved"] = bool(body["resolved"])
    if "digested" in body:
        update_kwargs["digested"] = bool(body["digested"])
    if "seq" in body:
        update_kwargs["seq"] = int(body["seq"])
    if not update_kwargs:
        return JSONResponse({"error": "no fields to update"}, status_code=400)

    ok = await bucket_mgr.update(bucket_id, **update_kwargs)
    if not ok:
        return JSONResponse({"error": "not found"}, status_code=404)
    if "content" in body:
        asyncio.get_running_loop().create_task(_refresh_card_embedding(bucket_id, str(update_kwargs["content"])))
    return JSONResponse({"message": "updated", "id": bucket_id})


@mcp.custom_route("/api/cards", methods=["GET"])
async def api_cards_list(request):
    from starlette.responses import JSONResponse

    try:
        all_buckets = await bucket_mgr.list_all(include_archive=False)
        cards = []
        for b in all_buckets:
            meta = b.get("metadata") or {}
            body = b.get("content") or ""
            cards.append({
                "id": b["id"],
                "title": meta.get("name", ""),
                "content": body,
                "tags": meta.get("tags", []),
                "domain": meta.get("domain", []),
                "allow_resurface": _allow_resurface(meta),
                "createdAt": str(meta.get("created") or ""),
                "updatedAt": str(meta.get("last_active") or ""),
                "recall_count": meta.get("activation_count", 0),
                "resolved": meta.get("resolved", False),
                "seq": meta.get("seq", 0),
            })
        return JSONResponse(cards)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@mcp.custom_route("/api/cards", methods=["POST"])
async def api_cards_create(request):
    from starlette.responses import JSONResponse

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    content = str(body.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "content is required"}, status_code=400)
    if "allow_resurface" in body and type(body["allow_resurface"]) is not bool:
        return JSONResponse({"error": "allow_resurface must be boolean"}, status_code=400)

    bucket_id = await bucket_mgr.create(
        content=content,
        tags=body.get("tags") or [],
        domain=body.get("domain") or ["未分类"],
        name=body.get("name") or body.get("title") or None,
        seq=int(body.get("seq") or 0),
        allow_resurface=body.get("allow_resurface"),
        event_date=body.get("event_date"),
    )
    try:
        await embedding_engine.generate_and_store(bucket_id, content)
    except Exception:
        pass
    return JSONResponse({"id": bucket_id, "message": "created"})


@mcp.custom_route("/api/cards/{card_id}", methods=["PUT"])
async def api_cards_update(request):
    from starlette.responses import JSONResponse

    card_id = request.path_params.get("card_id", "")
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    update_kwargs: dict[str, Any] = {}
    if "allow_resurface" in body:
        if type(body["allow_resurface"]) is not bool:
            return JSONResponse({"error": "allow_resurface must be boolean"}, status_code=400)
        update_kwargs["allow_resurface"] = body["allow_resurface"]
    if "recall_count" in body:
        update_kwargs["activation_count"] = int(body["recall_count"])
    if "resolved" in body:
        update_kwargs["resolved"] = bool(body["resolved"])
    if "seq" in body:
        update_kwargs["seq"] = int(body["seq"])
    if "tags" in body:
        update_kwargs["tags"] = body["tags"]
    if "content" in body:
        update_kwargs["content"] = body["content"]
    if not update_kwargs:
        return JSONResponse({"message": "ignored", "id": card_id})
    ok = await bucket_mgr.update(card_id, **update_kwargs)
    return JSONResponse(
        {"message": "updated", "id": card_id} if ok else {"error": "not found"},
        status_code=200 if ok else 404,
    )


@mcp.custom_route("/api/cards/{card_id}", methods=["DELETE"])
async def api_cards_delete(request):
    from starlette.responses import JSONResponse

    card_id = request.path_params.get("card_id", "")
    bucket = await bucket_mgr.get(card_id)
    if bucket and (bucket.get("metadata") or {}).get("protected"):
        return JSONResponse({"error": "protected card cannot be deleted", "id": card_id}, status_code=403)
    ok = await bucket_mgr.delete(card_id)
    if ok:
        embedding_engine.delete_embedding(card_id)
    return JSONResponse(
        {"message": "deleted", "id": card_id} if ok else {"error": "not found"},
        status_code=200 if ok else 404,
    )


@mcp.custom_route("/api/search", methods=["GET"])
async def api_search(request):
    from starlette.responses import JSONResponse

    query = request.query_params.get("q", "").strip()
    if not query:
        return JSONResponse({"error": "missing q parameter"}, status_code=400)
    matches = await bucket_mgr.search(query, limit=10)
    return JSONResponse([
        {
            "id": b["id"],
            "name": (b.get("metadata") or {}).get("name", b["id"]),
            "score": b.get("score", 0),
            "domain": (b.get("metadata") or {}).get("domain", []),
            "tags": (b.get("metadata") or {}).get("tags", []),
            "content_preview": strip_wikilinks(b.get("content", ""))[:1000],
        }
        for b in matches
    ])


if __name__ == "__main__":
    transport = str(config.get("transport", "streamable-http"))
    logger.info("Verdigris Engine starting | transport=%s host=%s port=%s", transport, SERVER_HOST, SERVER_PORT)
    if transport in ("sse", "streamable-http"):
        import uvicorn
        from starlette.middleware.cors import CORSMiddleware

        app = mcp.streamable_http_app() if transport == "streamable-http" else mcp.sse_app()
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["*"],
        )
        uvicorn.run(app, host=SERVER_HOST, port=SERVER_PORT, timeout_keep_alive=120)
    else:
        mcp.run(transport=transport)

"""Verdigris Engine common utilities and configuration loader.

Priority: environment variables > config.yaml > built-in defaults.
Derived in part from Ombre-Brain (MIT License).
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _resolve_path(raw: str, base_dir: str) -> str:
    if not raw:
        return base_dir
    if os.path.isabs(raw):
        return raw
    return os.path.abspath(os.path.join(base_dir, raw))


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load engine configuration from YAML file + environment overrides."""
    engine_dir = os.path.dirname(os.path.abspath(__file__))

    if config_path is None:
        config_path = (
            os.environ.get("VERDIGRIS_CONFIG")
            or os.environ.get("OMBRE_CONFIG")
            or os.path.join(engine_dir, "config.yaml")
        )

    config_base_dir = os.path.dirname(os.path.abspath(config_path)) if config_path else engine_dir

    defaults: dict[str, Any] = {
        "transport": "streamable-http",
        "log_level": "INFO",
        "server": {
            "host": "127.0.0.1",
            "port": 8000,
        },
        "storage": {
            "cards_dir": "./data/cards",
            "index_inputs_dir": "./data/index_inputs",
            "derived_index_dir": "./data/index",
            "state_dir": "./data/state",
        },
        "recall_gate": {
            "enabled": True,
            "provider": "deepseek",
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "",
            "temperature": 0.0,
            "timeout_seconds": 1.8,
            "max_tokens": 220,
            "short_text_skip_len": 12,
            "ignore_prefixes": ["[sticker"],
            "recall_keywords_force_search": [
                "还记得",
                "上次",
                "之前说过",
                "那次",
                "记不记得",
                "之前聊过",
                "以前我们",
            ],
        },
        "embedding": {
            "enabled": True,
            "model": "BAAI/bge-m3",
            "base_url": "https://api.siliconflow.cn/v1",
            "api_key": "",
        },
        "tagger": {
            "enabled": True,
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "",
            "max_tokens": 256,
            "temperature": 0.1,
        },
        "fts": {
            "custom_words": [],
        },
        "retrieval": {
            "embedding_model": "BAAI/bge-m3",
            "rrf_k": 60,
            "score_threshold": 0.60,
            "max_cards": 3,
            "allow_zero_recall": True,
            "date_boost": 0.12,
            "title_exact_boost": 0.40,
            "mood_filter_tags_when_low_or_angry": [
                "甜蜜",
                "日常调情",
            ],
            "generic_signpost_stop_tags": [
                "日常",
                "记录",
                "测试",
                "共识",
                "情绪",
                "沟通",
                "沟通共识",
                "相处方式",
                "温暖日常",
                "记忆库",
                "未分类",
            ],
        },
        "resurface": {
            "enabled": True,
            "cooldown_hours": 48,
            "min_age_days": 30,
            "trigger_probability": 0.50,
            "exclude_recent_count": 20,
            "cold_card_light_boost": True,
            "require_mood": "normal",
            "deny_tags": [
                "争执", "生气", "争吵", "冲突", "吵架", "矛盾",
                "难过", "低落", "伤心", "道歉", "检讨", "纠正",
                "共识", "规则", "约定", "技术", "代码", "网关",
                "身体", "健康", "生病", "不适", "疼痛", "焦虑",
                "反思", "边界", "医疗", "治疗", "分歧",
            ],
        },
        "write_policy": {
            "append_only_no_merge": True,
            "max_writes_per_turn": 2,
            "similarity_advisory_threshold": 0.75,
        },
        "matching": {
            "fuzzy_threshold": 50,
            "max_results": 5,
        },
        "timezone": "Asia/Shanghai",
    }

    config = defaults
    if config_path and os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as fh:
                file_config = yaml.safe_load(fh) or {}
            if isinstance(file_config, dict):
                config = _deep_merge(defaults, file_config)
            else:
                logging.warning("Config file is not a valid YAML mapping: %s", config_path)
        except yaml.YAMLError as exc:
            logging.warning("Failed to parse config file %s: %s", config_path, exc)

    # Sync retrieval.embedding_model -> embedding.model if not explicitly set
    ret_emb_model = (config.get("retrieval") or {}).get("embedding_model")
    if ret_emb_model and not ((config.get("embedding") or {}).get("model")):
        config.setdefault("embedding", {})["model"] = ret_emb_model

    # --- Environment variable overrides ---
    env = os.environ
    if env.get("VERDIGRIS_HOST"):
        config["server"]["host"] = env["VERDIGRIS_HOST"]
    if env.get("VERDIGRIS_PORT") or env.get("OMBRE_PORT"):
        try:
            config["server"]["port"] = int(env.get("VERDIGRIS_PORT") or env.get("OMBRE_PORT") or "8000")
        except ValueError:
            pass
    if env.get("VERDIGRIS_TRANSPORT") or env.get("OMBRE_TRANSPORT"):
        config["transport"] = env.get("VERDIGRIS_TRANSPORT") or env.get("OMBRE_TRANSPORT")
    if env.get("VERDIGRIS_LOG_LEVEL"):
        config["log_level"] = env["VERDIGRIS_LOG_LEVEL"]

    if env.get("VERDIGRIS_CARDS_DIR") or env.get("OMBRE_BUCKETS_DIR"):
        config["storage"]["cards_dir"] = env.get("VERDIGRIS_CARDS_DIR") or env.get("OMBRE_BUCKETS_DIR")
    if env.get("VERDIGRIS_INDEX_DIR") or env.get("OMBRE_DATE_INDEX_DIR"):
        config["storage"]["derived_index_dir"] = env.get("VERDIGRIS_INDEX_DIR") or env.get("OMBRE_DATE_INDEX_DIR")
    if env.get("VERDIGRIS_INDEX_INPUTS_DIR"):
        config["storage"]["index_inputs_dir"] = env["VERDIGRIS_INDEX_INPUTS_DIR"]
    if env.get("VERDIGRIS_STATE_DIR"):
        config["storage"]["state_dir"] = env["VERDIGRIS_STATE_DIR"]

    gate_key = env.get("VERDIGRIS_RECALL_GATE_API_KEY") or env.get("DEEPSEEK_API_KEY") or env.get("OMBRE_API_KEY") or ""
    if gate_key:
        config["recall_gate"]["api_key"] = gate_key
    if env.get("VERDIGRIS_RECALL_GATE_BASE_URL"):
        config["recall_gate"]["base_url"] = env["VERDIGRIS_RECALL_GATE_BASE_URL"]
    if env.get("VERDIGRIS_RECALL_GATE_MODEL"):
        config["recall_gate"]["model"] = env["VERDIGRIS_RECALL_GATE_MODEL"]

    tagger_key = env.get("VERDIGRIS_TAGGER_API_KEY") or gate_key
    if tagger_key:
        config["tagger"]["api_key"] = tagger_key
    if env.get("VERDIGRIS_TAGGER_BASE_URL"):
        config["tagger"]["base_url"] = env["VERDIGRIS_TAGGER_BASE_URL"]
    if env.get("VERDIGRIS_TAGGER_MODEL"):
        config["tagger"]["model"] = env["VERDIGRIS_TAGGER_MODEL"]

    emb_key = env.get("VERDIGRIS_EMBEDDING_API_KEY") or env.get("SILICONFLOW_API_KEY") or ""
    if emb_key:
        config["embedding"]["api_key"] = emb_key
    if env.get("VERDIGRIS_EMBEDDING_BASE_URL") or env.get("OMBRE_EMBEDDING_BASE_URL"):
        config["embedding"]["base_url"] = env.get("VERDIGRIS_EMBEDDING_BASE_URL") or env.get("OMBRE_EMBEDDING_BASE_URL")
    if env.get("VERDIGRIS_EMBEDDING_MODEL") or env.get("OMBRE_EMBEDDING_MODEL"):
        config["embedding"]["model"] = env.get("VERDIGRIS_EMBEDDING_MODEL") or env.get("OMBRE_EMBEDDING_MODEL")

    # Resolve storage paths relative to config file directory
    storage = config["storage"]
    storage["cards_dir"] = _resolve_path(storage["cards_dir"], config_base_dir)
    storage["index_inputs_dir"] = _resolve_path(storage["index_inputs_dir"], config_base_dir)
    storage["derived_index_dir"] = _resolve_path(storage["derived_index_dir"], config_base_dir)
    storage["state_dir"] = _resolve_path(storage["state_dir"], config_base_dir)

    # Compatibility alias for buckets_dir
    config["buckets_dir"] = storage["cards_dir"]

    # Ensure core directories exist
    os.makedirs(storage["cards_dir"], exist_ok=True)
    os.makedirs(os.path.join(storage["cards_dir"], "dynamic"), exist_ok=True)
    os.makedirs(storage["derived_index_dir"], exist_ok=True)
    os.makedirs(storage["state_dir"], exist_ok=True)

    return config


def setup_logging(level: str = "INFO") -> None:
    log_level = getattr(logging, str(level).upper(), logging.INFO)
    if not isinstance(log_level, int):
        log_level = logging.INFO
    logging.basicConfig(
        level=log_level,
        format="[%(asctime)s] %(name)s %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler()],
    )


def generate_bucket_id() -> str:
    return uuid.uuid4().hex[:12]


def strip_wikilinks(text: str) -> str:
    return re.sub(r"\[\[([^\]]+)\]\]", r"\1", text) if text else text


def sanitize_name(name: str) -> str:
    if not isinstance(name, str):
        return "unnamed"
    cleaned = re.sub(r"[^\w\s\u4e00-\u9fff-]", "", name, flags=re.UNICODE)
    cleaned = cleaned.strip()[:80]
    return cleaned if cleaned else "unnamed"


def safe_path(base_dir: str, filename: str) -> Path:
    base = Path(base_dir).resolve()
    target = (base / filename).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path safety check failed: {target} is not inside {base}") from exc
    return target


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")

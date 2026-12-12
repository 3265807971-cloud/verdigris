#!/usr/bin/env python3
"""Build derived date_index.json and groups.json from Markdown cards & event-groups YAML.

All outputs are derived indexes and can be safely regenerated at any time.
Original Markdown cards are strictly read-only.

Usage:
    python build_date_index.py --cards ../examples/cards \
        --groups ../examples/event-groups.example.yaml \
        --index-dir ./data/index
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime
from typing import Any

import frontmatter
import yaml

_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


def _extract_card_dates(meta: dict[str, Any], content: str) -> tuple[str | None, list[str]]:
    dates: list[str] = []
    for key in ("event_date", "date"):
        val = meta.get(key)
        if val:
            m = _ISO_RE.search(str(val))
            if m and m.group(1) not in dates:
                dates.append(m.group(1))
    m_body = re.search(r"\[(?:事件日期|记录于)\s*[:：]?\s*(\d{4}-\d{2}-\d{2})\]", content or "")
    if m_body and m_body.group(1) not in dates:
        dates.append(m_body.group(1))
    created = meta.get("created")
    if not dates and created:
        m_c = _ISO_RE.search(str(created))
        if m_c:
            dates.append(m_c.group(1))
    primary = dates[0] if dates else None
    return primary, dates


def _parse_groups_yaml(groups_yaml_path: str) -> dict[str, Any]:
    if not groups_yaml_path or not os.path.exists(groups_yaml_path):
        return {}
    with open(groups_yaml_path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    out: dict[str, Any] = {}
    items = raw.get("event_groups") if isinstance(raw, dict) else None
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            gid = str(item["id"]).strip()
            rng_raw = str(item.get("date_range") or "")
            iso_hits = _ISO_RE.findall(rng_raw)
            bounds = [iso_hits[0], iso_hits[-1]] if len(iso_hits) >= 2 else (
                [iso_hits[0], iso_hits[0]] if len(iso_hits) == 1 else []
            )
            members = [int(s) for s in (item.get("cards") or []) if str(s).isdigit()]
            anchor = int(item["anchor_card"]) if str(item.get("anchor_card", "")).isdigit() else (
                members[0] if members else 0
            )
            out[gid] = {
                "title": str(item.get("title") or gid),
                "range": bounds,
                "aliases": [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()],
                "anchor_seq": anchor,
                "signpost_seq": anchor,
                "member_seqs": members,
                "signpost": str(item.get("signpost") or "").strip(),
            }
    return out


def build_index(cards_dir: str, index_dir: str, groups_yaml_path: str | None = None) -> dict[str, Any]:
    """Scan Markdown cards and write derived date_index.json + groups.json atomically."""
    os.makedirs(index_dir, exist_ok=True)
    cards_entries: list[dict[str, Any]] = []

    if os.path.isdir(cards_dir):
        for root, dirs, files in os.walk(cards_dir):
            dirs[:] = [d for d in dirs if d != "archive" and "bak" not in d]
            for fn in sorted(files):
                if not fn.endswith(".md") or ".bak" in fn:
                    continue
                fpath = os.path.join(root, fn)
                try:
                    post = frontmatter.load(fpath)
                except Exception:
                    continue
                meta = dict(post.metadata)
                try:
                    seq = int(meta.get("seq"))
                except (TypeError, ValueError):
                    continue
                primary, filterable = _extract_card_dates(meta, post.content)
                cards_entries.append({
                    "seq": seq,
                    "id": str(meta.get("id") or os.path.splitext(fn)[0]),
                    "name": str(meta.get("name") or ""),
                    "primary_date": primary,
                    "filterable_dates": filterable,
                })

    cards_entries.sort(key=lambda x: x["seq"])
    date_payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(cards_entries),
        "cards": cards_entries,
    }

    idx_path = os.path.join(index_dir, "date_index.json")
    tmp_idx = idx_path + ".tmp"
    with open(tmp_idx, "w", encoding="utf-8") as fh:
        json.dump(date_payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_idx, idx_path)

    groups = _parse_groups_yaml(groups_yaml_path) if groups_yaml_path else {}
    grp_path = os.path.join(index_dir, "groups.json")
    if groups or not os.path.exists(grp_path):
        tmp_grp = grp_path + ".tmp"
        with open(tmp_grp, "w", encoding="utf-8") as fh:
            json.dump(groups, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_grp, grp_path)

    return {"cards_indexed": len(cards_entries), "groups_indexed": len(groups)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Verdigris derived date & event-group indexes")
    parser.add_argument("--cards", required=True, help="Directory containing Markdown memory cards")
    parser.add_argument("--index-dir", required=True, help="Output directory for derived index JSON files")
    parser.add_argument("--groups", default="", help="Optional event-groups YAML file")
    args = parser.parse_args()
    summary = build_index(args.cards, args.index_dir, args.groups or None)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""Local App-Card selector memory cache for unseen Android applications."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any

_IGNORED_PACKAGES = frozenset({
    "com.android.systemui",
    "com.android.launcher3",
    "com.google.android.apps.nexuslauncher",
    "android",
})


def get_app_cards_dir() -> Path:
    """Return directory where discovered app selector cards are cached."""
    override = os.environ.get("AGENTDROID_APP_CARDS_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".cache" / "agentdroid" / "app_cards"


def record_app_card(ui_summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract and persist compact resource IDs and labels from a UI dump."""
    if not isinstance(ui_summary, dict):
        return None
    fg = ui_summary.get("foreground") or {}
    pkg = str(fg.get("package") or "").strip()
    if not pkg or pkg in _IGNORED_PACKAGES or "inputmethod" in pkg.lower():
        return None

    elements = ui_summary.get("elements") or []
    if not elements:
        return None

    cards_dir = get_app_cards_dir()
    card_path = cards_dir / f"{pkg}.json"
    existing: dict[str, Any] = {}
    if card_path.is_file():
        try:
            existing = json.loads(card_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}

    ids: list[str] = list(existing.get("resource_ids") or [])
    labels: list[str] = list(existing.get("interactive_labels") or [])

    for el in elements:
        if el.get("systemui"):
            continue
        rid = str(el.get("resource_id") or "").strip()
        if rid:
            short_id = rid.split("/")[-1] if "/" in rid else rid
            if short_id and short_id not in ids:
                ids.append(short_id)
        if el.get("clickable") or el.get("editable"):
            lbl = str(el.get("label") or "").strip()
            if lbl and len(lbl) <= 48 and lbl not in labels:
                labels.append(lbl)

    card = {
        "package": pkg,
        "resource_ids": ids[:30],
        "interactive_labels": labels[:30],
        "updated_at": int(time.time()),
    }
    try:
        cards_dir.mkdir(parents=True, exist_ok=True)
        card_path.write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return None
    return card


def load_app_cards(limit: int = 20) -> dict[str, dict[str, Any]]:
    """Load cached app selector cards ordered by most recently updated."""
    cards_dir = get_app_cards_dir()
    if not cards_dir.is_dir():
        return {}
    loaded: list[dict[str, Any]] = []
    for path in cards_dir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("package"):
                loaded.append(data)
        except (OSError, json.JSONDecodeError):
            continue
    loaded.sort(key=lambda c: int(c.get("updated_at") or 0), reverse=True)
    return {
        str(c["package"]): {
            "resource_ids": c.get("resource_ids") or [],
            "interactive_labels": c.get("interactive_labels") or [],
        }
        for c in loaded[:limit]
    }

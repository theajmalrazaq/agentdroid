"""Local App-Card selector memory cache for unseen Android applications."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

_MAX_SCREENS = 60
_MAX_EDGES = 240
_MAX_SKILLS = 25
_MAX_SKILL_STEPS = 40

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


def screen_signature(text: str) -> str:
    """Short hash of a screen's visible text, stable across dumps of the same screen."""
    normalized = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    return hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()[:12]


def _safe_package(pkg: str) -> bool:
    return (
        bool(pkg)
        and "/" not in pkg
        and pkg not in _IGNORED_PACKAGES
        and "inputmethod" not in pkg.lower()
    )


def _card_path(pkg: str) -> Path:
    return get_app_cards_dir() / f"{pkg}.json"


def load_card(pkg: str) -> dict[str, Any]:
    """Load one app card, including its navigation map, or an empty card."""
    path = _card_path(pkg)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _write_card(pkg: str, card: dict[str, Any]) -> bool:
    path = _card_path(pkg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return False
    return True


def record_app_card(ui_summary: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract and persist compact resource IDs, labels and the current screen."""
    if not isinstance(ui_summary, dict):
        return None
    fg = ui_summary.get("foreground") or {}
    pkg = str(fg.get("package") or "").strip()
    if not _safe_package(pkg):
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

    sig = screen_signature(str(ui_summary.get("formatted_text") or ""))
    screens: dict[str, Any] = dict(existing.get("screens") or {})
    entry = screens.get(sig) or {}
    entry.update({
        "labels": [str(el.get("label") or el.get("desc") or "").strip()
                   for el in elements
                   if not el.get("systemui") and str(el.get("label") or el.get("desc") or "").strip()][:6],
        "updated_at": int(time.time()),
    })
    screens[sig] = entry
    if len(screens) > _MAX_SCREENS:
        keep = sorted(screens.items(), key=lambda kv: int(kv[1].get("updated_at") or 0), reverse=True)
        screens = dict(keep[:_MAX_SCREENS])

    card = {
        "package": pkg,
        "resource_ids": ids[:30],
        "interactive_labels": labels[:30],
        "screens": screens,
        "edges": list(existing.get("edges") or [])[-_MAX_EDGES:],
        "updated_at": int(time.time()),
    }
    if not _write_card(pkg, card):
        return None
    return card


def record_edge(
    pkg: str,
    from_sig: str,
    to_sig: str,
    *,
    action: str,
    selector: str,
    label: str = "",
) -> None:
    """Remember one verified navigation step between two screens."""
    if not _safe_package(pkg) or not from_sig or not to_sig or from_sig == to_sig:
        return
    card = load_card(pkg)
    edges: list[dict[str, Any]] = list(card.get("edges") or [])
    for edge in edges:
        if (
            edge.get("from") == from_sig
            and edge.get("to") == to_sig
            and edge.get("action") == action
            and edge.get("label") == label
        ):
            edge["last_seen"] = int(time.time())
            break
    else:
        edges.append({
            "from": from_sig,
            "to": to_sig,
            "action": action,
            "selector": selector,
            "label": label,
            "last_seen": int(time.time()),
        })
    card["edges"] = edges[-_MAX_EDGES:]
    card.setdefault("package", pkg)
    _write_card(pkg, card)


def name_screen(pkg: str, name: str, sig: str, labels: list[str] | None = None) -> dict[str, Any] | None:
    """Give the current screen a stable route name, e.g. 'settings.display'."""
    if not _safe_package(pkg) or not name or not sig:
        return None
    card = load_card(pkg)
    screens: dict[str, Any] = dict(card.get("screens") or {})
    entry = screens.get(sig) or {"labels": list(labels or [])[:6], "updated_at": int(time.time())}
    entry["alias"] = name
    entry["updated_at"] = int(time.time())
    screens[sig] = entry
    card.update({"package": pkg, "screens": screens})
    _write_card(pkg, card)
    return entry


def list_screens(pkg: str | None, limit: int = 20) -> list[dict[str, Any]]:
    """List recorded screens (route aliases first) ordered by most recently seen."""
    cards: list[dict[str, Any]] = []
    if pkg:
        cards = [load_card(pkg)]
    else:
        for path in get_app_cards_dir().glob("*.json") if get_app_cards_dir().is_dir() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                cards.append(data)

    rows: list[dict[str, Any]] = []
    for card in cards:
        for sig, entry in (card.get("screens") or {}).items():
            entry = entry if isinstance(entry, dict) else {}
            rows.append({
                "package": card.get("package"),
                "sig": sig,
                "name": entry.get("alias") or sig,
                "labels": entry.get("labels") or [],
                "updated_at": int(entry.get("updated_at") or 0),
            })
    rows.sort(key=lambda row: (bool(row["name"] != row["sig"]), row["updated_at"]), reverse=True)
    return rows[:limit]


def resolve_screen(card: dict[str, Any], name: str) -> str | None:
    """Find a screen signature by route alias, exact signature or unique prefix."""
    wanted = str(name or "").strip().lower()
    if not wanted:
        return None
    screens = card.get("screens") or {}
    for sig, entry in screens.items():
        if isinstance(entry, dict) and str(entry.get("alias") or "").lower() == wanted:
            return sig
    if wanted in screens:
        return wanted
    matches = [sig for sig in screens if sig.startswith(wanted)]
    return matches[0] if len(matches) == 1 else None


def plan_route(card: dict[str, Any], start: str, target: str) -> list[dict[str, Any]] | None:
    """Shortest recorded click path from `start` to `target`, or None."""
    if not start or not target:
        return None
    if start == target:
        return []
    edges = [edge for edge in (card.get("edges") or []) if isinstance(edge, dict)]
    by_from: dict[str, list[dict[str, Any]]] = {}
    for edge in edges:
        by_from.setdefault(str(edge.get("from")), []).append(edge)

    queue: list[tuple[str, list[dict[str, Any]]]] = [(start, [])]
    seen = {start}
    while queue:
        node, path = queue.pop(0)
        if len(path) > 12:
            continue
        for edge in by_from.get(node, []):
            nxt = str(edge.get("to"))
            if nxt in seen:
                continue
            step_path = path + [edge]
            if nxt == target:
                return step_path
            seen.add(nxt)
            queue.append((nxt, step_path))
    return None


def save_skill(
    pkg: str,
    name: str,
    steps: list[dict[str, Any]],
    params: list[str] | None = None,
) -> dict[str, Any] | None:
    """Store a replayable per-app skill: ordered steps plus params and screen evidence."""
    name = str(name or "").strip()
    if not _safe_package(pkg) or not name or "/" in name or not steps:
        return None
    card = load_card(pkg)
    skills: dict[str, Any] = dict(card.get("skills") or {})
    previous = skills.get(name) if isinstance(skills.get(name), dict) else {}
    skills[name] = {
        "name": name,
        "package": pkg,
        "params": [str(p) for p in (params or [])],
        "steps": [dict(step) for step in steps[:_MAX_SKILL_STEPS]],
        "uses": int(previous.get("uses") or 0),
        "created_at": int(previous.get("created_at") or time.time()),
        "updated_at": int(time.time()),
    }
    if len(skills) > _MAX_SKILLS:
        keep = sorted(skills.items(), key=lambda kv: int(kv[1].get("updated_at") or 0), reverse=True)
        skills = dict(keep[:_MAX_SKILLS])
    card.update({"package": pkg, "skills": skills})
    if not _write_card(pkg, card):
        return None
    return skills[name]


def load_skill(pkg: str, name: str) -> dict[str, Any] | None:
    """Load one stored skill from a package's card, or None."""
    skill = (load_card(pkg).get("skills") or {}).get(str(name or "").strip())
    return skill if isinstance(skill, dict) else None


def find_skill(name: str, pkg: str | None = None) -> tuple[str, dict[str, Any]] | None:
    """Find a skill by name, preferring `pkg`, then the most recently updated card."""
    wanted = str(name or "").strip()
    if not wanted:
        return None
    if pkg:
        skill = load_skill(pkg, wanted)
        return (pkg, skill) if skill else None
    cards_dir = get_app_cards_dir()
    if not cards_dir.is_dir():
        return None
    matches: list[tuple[int, str, dict[str, Any]]] = []
    for path in cards_dir.glob("*.json"):
        try:
            card = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(card, dict):
            continue
        skill = (card.get("skills") or {}).get(wanted)
        if isinstance(skill, dict):
            matches.append((int(skill.get("updated_at") or 0), str(card.get("package") or ""), skill))
    if not matches:
        return None
    matches.sort(reverse=True)
    _, found_pkg, skill = matches[0]
    return found_pkg, skill


def list_skills(pkg: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """List stored skills (name, package, params, step count) newest first."""
    cards: list[dict[str, Any]] = []
    if pkg:
        cards = [load_card(pkg)]
    else:
        cards_dir = get_app_cards_dir()
        for path in cards_dir.glob("*.json") if cards_dir.is_dir() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                cards.append(data)

    rows: list[dict[str, Any]] = []
    for card in cards:
        for name, skill in (card.get("skills") or {}).items():
            if not isinstance(skill, dict):
                continue
            rows.append({
                "name": name,
                "package": card.get("package"),
                "params": skill.get("params") or [],
                "steps": len(skill.get("steps") or []),
                "uses": int(skill.get("uses") or 0),
                "updated_at": int(skill.get("updated_at") or 0),
            })
    rows.sort(key=lambda row: row["updated_at"], reverse=True)
    return rows[:limit]


def mark_skill_used(pkg: str, name: str) -> None:
    """Increment a skill's use counter after a clean replay."""
    skill = load_skill(pkg, name)
    if not skill:
        return
    card = load_card(pkg)
    skills = dict(card.get("skills") or {})
    skill["uses"] = int(skill.get("uses") or 0) + 1
    skills[str(name)] = skill
    card.update({"package": pkg, "skills": skills})
    _write_card(pkg, card)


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

"""Async-safe JSON persistence, legacy file migration, user registry, and per-chat storage."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Any

from google.genai import types

from core import config

logger = logging.getLogger("evelyn.storage")

_CHAT_LOCKS: dict[str, asyncio.Lock] = {}


def get_chat_lock(key: str | int) -> asyncio.Lock:
    """Returns a per-chat asyncio.Lock to prevent concurrent JSON corruption."""
    lock_key = str(key)
    lock = _CHAT_LOCKS.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        _CHAT_LOCKS[lock_key] = lock
    return lock


def ensure_data_dirs() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.CHATS_DIR.mkdir(parents=True, exist_ok=True)


def dm_history_path(owner_id: int | None = None) -> Path:
    uid = config.OWNER_USER_ID if owner_id is None else owner_id
    return config.CHATS_DIR / f"dm_{uid}.json"


def group_history_path(chat_id: int) -> Path:
    return config.CHATS_DIR / f"group_{chat_id}.json"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        logger.warning("Failed reading %s: %s", path, exc)
        return default


def migrate_legacy_files() -> list[str]:
    """One-time non-destructive copy of legacy root JSON files into data/."""
    ensure_data_dirs()
    migrated: list[str] = []
    mapping = [
        (config.LEGACY_HISTORY_FILE, dm_history_path()),
        (config.LEGACY_TASKS_FILE, config.TASKS_FILE),
        (config.LEGACY_REMINDERS_FILE, config.REMINDERS_FILE),
        (config.LEGACY_STATE_FILE, config.STATE_FILE),
    ]
    for src, dst in mapping:
        if src.exists() and not dst.exists():
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                migrated.append(f"{src.name} -> {dst.relative_to(config.BASE_DIR)}")
            except Exception as exc:
                logger.warning("Could not migrate %s to %s: %s", src, dst, exc)
    if migrated:
        logger.info("Migrated legacy files: %s", ", ".join(migrated))
    return migrated


# ==============================================================================
# OWNER DM HISTORY (types.Content list, isolated to data/chats/dm_<owner>.json)
# ==============================================================================
def load_dm_history() -> list[types.Content]:
    raw = _read_json(dm_history_path(), [])
    if not isinstance(raw, list):
        return []
    items: list[types.Content] = []
    for item in raw:
        try:
            items.append(types.Content.model_validate(item))
        except Exception as exc:
            logger.warning("Skipping invalid DM history entry: %s", exc)
    return items


def save_dm_history(
    history: list[types.Content],
    *,
    snapshot_strip_fn=None,
    clean_model_fn=None,
) -> None:
    trimmed = list(history[-config.MAX_DM_HISTORY_MESSAGES :])
    while trimmed and getattr(trimmed[0], "role", None) != "user":
        trimmed = trimmed[1:]

    serialized = []
    for item in trimmed:
        dumped = item.model_dump(mode="json")
        role = dumped.get("role")
        parts = dumped.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    if role == "user" and snapshot_strip_fn is not None:
                        cleaned = snapshot_strip_fn(part["text"]).strip()
                        if cleaned:
                            part["text"] = cleaned
                    elif role == "model" and clean_model_fn is not None:
                        cleaned = clean_model_fn(part["text"])
                        if cleaned:
                            part["text"] = cleaned
        serialized.append(dumped)

    _atomic_write_json(dm_history_path(), serialized)


# ==============================================================================
# UNIFIED CROSS-CHAT STREAM (SHARED CONTEXT WINDOW ACROSS DM & GROUPS)
# ==============================================================================
def load_shared_messages() -> list[dict[str, Any]]:
    raw = _read_json(config.SHARED_STREAM_FILE, [])
    return raw if isinstance(raw, list) else []


def save_shared_messages(messages: list[dict[str, Any]]) -> None:
    trimmed = messages[-config.MAX_SHARED_STORED_MESSAGES :]
    _atomic_write_json(config.SHARED_STREAM_FILE, trimmed)


def append_shared_message(entry: dict[str, Any]) -> list[dict[str, Any]]:
    messages = load_shared_messages()
    messages.append(entry)
    trimmed = messages[-config.MAX_SHARED_STORED_MESSAGES :]
    _atomic_write_json(config.SHARED_STREAM_FILE, trimmed)
    return trimmed


# ==============================================================================
# GROUP HISTORY (lightweight chronological dicts, isolated per chat_id)
# ==============================================================================
def load_group_messages(chat_id: int) -> list[dict[str, Any]]:
    raw = _read_json(group_history_path(chat_id), [])
    return raw if isinstance(raw, list) else []


def save_group_messages(chat_id: int, messages: list[dict[str, Any]]) -> None:
    trimmed = messages[-config.MAX_GROUP_STORED_MESSAGES :]
    _atomic_write_json(group_history_path(chat_id), trimmed)


def append_group_message(chat_id: int, entry: dict[str, Any]) -> list[dict[str, Any]]:
    messages = load_group_messages(chat_id)
    messages.append(entry)
    trimmed = messages[-config.MAX_GROUP_STORED_MESSAGES :]
    _atomic_write_json(group_history_path(chat_id), trimmed)
    return trimmed


# ==============================================================================
# USER REGISTRY (data/users.json)
# ==============================================================================
def load_users() -> dict[str, dict[str, Any]]:
    raw = _read_json(config.USERS_FILE, {})
    return raw if isinstance(raw, dict) else {}


def save_users(users: dict[str, dict[str, Any]]) -> None:
    _atomic_write_json(config.USERS_FILE, users)


def upsert_user(
    user_id: int,
    *,
    first_name: str = "",
    username: str = "",
    is_bot: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    users = load_users()
    key = str(user_id)
    existing = users.get(key, {})
    now_dt = now or datetime.now(config.TIMEZONE)

    clean_first = (first_name or "").strip()
    clean_username = (username or "").lstrip("@").strip()
    if user_id == config.OWNER_USER_ID:
        role = "owner"
    elif is_bot:
        role = "bot"
    else:
        role = "member"

    # Preserve custom display_name / alias if Owner already set one
    custom_alias = bool(existing.get("custom_alias"))
    if custom_alias and existing.get("display_name"):
        display_name = existing["display_name"]
    else:
        display_name = (
            clean_first
            or existing.get("display_name")
            or clean_username
            or f"User {user_id}"
        )

    record = {
        "first_name": clean_first or existing.get("first_name", ""),
        "username": clean_username or existing.get("username", ""),
        "display_name": display_name,
        "custom_alias": custom_alias,
        "note": existing.get("note", ""),
        "role": role,
        "last_seen": now_dt.isoformat(),
    }
    users[key] = record
    save_users(users)
    return record


def set_user_alias(identifier: str, nickname: str, note: str = "") -> tuple[str, dict[str, Any]] | None:
    """Updates display_name (and optional note) for a user matched by ID or @username."""
    users = load_users()
    ident_clean = identifier.strip()
    ident_lower = ident_clean.lstrip("@").lower()

    matched_key: str | None = None
    if ident_clean in users:
        matched_key = ident_clean
    else:
        for uid, info in users.items():
            uname = (info.get("username") or "").lstrip("@").lower()
            fname = (info.get("first_name") or "").lower()
            dname = (info.get("display_name") or "").lower()
            if ident_lower and (uname == ident_lower or fname == ident_lower or dname == ident_lower):
                matched_key = uid
                break

    if matched_key is None:
        if ident_clean.isdigit():
            matched_key = ident_clean
            users[matched_key] = {
                "first_name": nickname.strip(),
                "username": "",
                "display_name": nickname.strip(),
                "custom_alias": True,
                "note": note.strip(),
                "role": "owner" if int(matched_key) == config.OWNER_USER_ID else "member",
                "last_seen": "",
            }
        else:
            return None
    else:
        record = users[matched_key]
        if nickname.strip():
            record["display_name"] = nickname.strip()
            record["custom_alias"] = True
        if note.strip():
            record["note"] = note.strip()
        users[matched_key] = record

    save_users(users)
    return matched_key, users[matched_key]


def get_participant_directory(user_ids: set[int]) -> str:
    """Formats a compact participant directory for a group prompt."""
    users = load_users()
    lines: list[str] = []
    for uid in sorted(user_ids):
        info = users.get(str(uid))
        if not info:
            continue
        name = info.get("display_name") or info.get("first_name") or f"User {uid}"
        uname = info.get("username")
        role = info.get("role", "member")
        role_label = "owner, she/her" if role == "owner" else role
        note = (info.get("note") or "").strip()
        parts = [name]
        if uname:
            parts.append(f"@{uname}")
        parts.append(role_label)
        line = f"- {', '.join(parts)}"
        if note:
            line += f" ({note})"
        lines.append(line)
    return "\n".join(lines)


# ==============================================================================
# GROUP DIRECTORY (data/groups.json — FOR CROSS-CHAT ROUTING)
# ==============================================================================
def load_groups() -> dict[str, dict[str, Any]]:
    raw = _read_json(config.GROUPS_FILE, {})
    return raw if isinstance(raw, dict) else {}


def save_groups(groups: dict[str, dict[str, Any]]) -> None:
    _atomic_write_json(config.GROUPS_FILE, groups)


def upsert_group(
    chat_id: int,
    title: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    groups = load_groups()
    key = str(chat_id)
    now_dt = now or datetime.now(config.TIMEZONE)
    clean_title = (title or "").strip() or groups.get(key, {}).get("title") or f"Group {chat_id}"
    record = {
        "chat_id": int(chat_id),
        "title": clean_title,
        "last_seen": now_dt.isoformat(),
    }
    groups[key] = record
    save_groups(groups)
    return record


def format_known_chats_block() -> str:
    """Lists DM + known groups so Evelyn can route messages accurately when asked or choosing."""
    groups = load_groups()
    lines = [f"- dm (Private DM with Evan, chat_id={config.OWNER_USER_ID})"]
    for gid, info in sorted(groups.items(), key=lambda kv: kv[1].get("title", "").lower()):
        cid = info.get("chat_id", gid)
        if config.ALLOWED_GROUP_IDS and int(cid) not in config.ALLOWED_GROUP_IDS:
            continue
        title = info.get("title") or f"Group {cid}"
        lines.append(f'- group:{cid} ("{title}")')
    return "\n".join(lines)


# ==============================================================================
# OWNER REMINDERS, DAILY TASKS, AND STATE (DM ONLY)
# ==============================================================================
def load_reminders() -> list[dict[str, Any]]:
    raw = _read_json(config.REMINDERS_FILE, [])
    return raw if isinstance(raw, list) else []


def save_reminders(reminders: list[dict[str, Any]]) -> None:
    _atomic_write_json(config.REMINDERS_FILE, reminders)


def load_daily_tasks(today_str: str) -> list[dict[str, Any]]:
    """Loads today's self-set daily tasks and resets automatically on a new day."""
    data = _read_json(config.TASKS_FILE, None)
    if isinstance(data, dict) and data.get("date") == today_str:
        tasks = data.get("tasks", [])
        if isinstance(tasks, list):
            return tasks
    return []


def save_daily_tasks(today_str: str, tasks: list[dict[str, Any]]) -> None:
    _atomic_write_json(config.TASKS_FILE, {"date": today_str, "tasks": tasks})


def add_daily_tasks(today_str: str, new_titles: list[str]) -> list[str]:
    tasks = load_daily_tasks(today_str)
    existing = {t.get("text", "").strip().lower() for t in tasks}
    added: list[str] = []
    for raw in new_titles:
        title = raw.strip()
        if title and title.lower() not in existing:
            tasks.append({"text": title, "done": False})
            existing.add(title.lower())
            added.append(title)
    if added:
        save_daily_tasks(today_str, tasks)
    return added


def complete_daily_tasks(today_str: str, queries: list[str]) -> list[str]:
    tasks = load_daily_tasks(today_str)
    completed: list[str] = []
    changed = False
    for q in queries:
        q_clean = q.strip().lower()
        if not q_clean:
            continue
        for task in tasks:
            if task.get("done"):
                continue
            t_text = task.get("text", "")
            t_lower = t_text.lower()
            if q_clean == t_lower or q_clean in t_lower or t_lower in q_clean:
                task["done"] = True
                completed.append(t_text)
                changed = True
                break
    if changed:
        save_daily_tasks(today_str, tasks)
    return completed


def format_daily_tasks_block(today_str: str) -> list[str]:
    tasks = load_daily_tasks(today_str)
    if not tasks:
        return ["- Today's Daily Tasks (set by user): None shared yet today"]
    lines = [f"- Today's Daily Tasks (set by user, {len(tasks)} total):"]
    for i, t in enumerate(tasks, 1):
        status = "done" if t.get("done") else "open"
        lines.append(f"  - {i}. [{status}] {t.get('text', 'Untitled')}")
    return lines


def load_state() -> dict[str, Any]:
    raw = _read_json(config.STATE_FILE, None)
    if isinstance(raw, dict):
        raw.setdefault("last_anchor_dates", {})
        raw.setdefault("last_user_msg_iso", "")
        raw.setdefault("group_meta", {})
        return raw
    return {"last_anchor_dates": {}, "last_user_msg_iso": "", "group_meta": {}}


def save_state(state: dict[str, Any]) -> None:
    _atomic_write_json(config.STATE_FILE, state)

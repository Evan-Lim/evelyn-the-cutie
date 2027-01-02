"""Configuration and environment loading for Evelyn."""

from __future__ import annotations

import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Credentials & Secrets (loaded from .env or process environment)
GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
LLM_API_KEY: str = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL: str = os.getenv("LLM_BASE_URL", "https://hollowapi.cv/v1").strip().rstrip("/")
LLM_MODEL: str = os.getenv("LLM_MODEL", "gpt-6.2-sol").strip() or "gpt-6.2-sol"
LLM_PROVIDER: str = (
    os.getenv("LLM_PROVIDER", "openai" if LLM_API_KEY else "gemini").strip().lower()
    or "gemini"
)
TELEGRAM_TOKEN: str = os.getenv("TELEGRAM_TOKEN", "").strip()
OWNER_USER_ID: int = int(os.getenv("OWNER_USER_ID", "5018698668").strip())

# Read-only Supabase credentials for Autumn (Owner DM only)
SUPABASE_URL: str = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_ANON_KEY: str = os.getenv("SUPABASE_ANON_KEY", "").strip()


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            result.add(int(cleaned))
        except ValueError:
            continue
    return result


def _parse_bool(raw: str, default: bool = False) -> bool:
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


ALLOWED_GROUP_IDS: set[int] = _parse_int_set(os.getenv("ALLOWED_GROUP_IDS", ""))
ALLOW_OTHER_DMS: bool = _parse_bool(os.getenv("ALLOW_OTHER_DMS", "false"), default=False)

# Timezones
TIMEZONE = ZoneInfo("Asia/Kuala_Lumpur")
QUOTA_TIMEZONE = ZoneInfo("America/Los_Angeles")

# Model & Conversation Windows
GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
ACTIVE_MODEL: str = LLM_MODEL if LLM_PROVIDER == "openai" else GEMINI_MODEL
MAX_DM_HISTORY_MESSAGES: int = 30
MAX_GROUP_STORED_MESSAGES: int = 40
MAX_GROUP_CONTEXT_MESSAGES: int = 28
MAX_SHARED_STORED_MESSAGES: int = 80
MAX_SHARED_CONTEXT_MESSAGES: int = 50
MAX_CONTEXT_CHARS: int = int(os.getenv("MAX_CONTEXT_CHARS", "12000"))
MAX_BUBBLES: int = 5

# Gemini Free-Tier Quota Protection (500 RPD / 15 RPM / 250k TPM)
DAILY_QUOTA_LIMIT: int = int(os.getenv("DAILY_QUOTA_LIMIT", "500"))
OWNER_DAILY_RESERVE: int = int(os.getenv("OWNER_DAILY_RESERVE", "100"))
GROUP_CHIME_IN_DAILY_CAP: int = int(os.getenv("GROUP_CHIME_IN_DAILY_CAP", "400"))
RPM_SOFT_CAP: int = int(os.getenv("RPM_SOFT_CAP", "12"))

# Scheduler (Owner DM only)
TICK_INTERVAL_SECONDS: int = 1200  # 20 minutes between spontaneous check-in rolls
RANDOM_CHECK_CHANCE: float = 0.45
COOLDOWN_MINUTES: int = 15
MAX_UNANSWERED_RANDOM_CHECKINS: int = 2

# Group Trigger & Active Human Participation Tuning
GROUP_REPLY_COOLDOWN_SECONDS: float = 4.0
GROUP_FOLLOWUP_WINDOW_SECONDS: float = 90.0
GROUP_MAX_CONSECUTIVE_FOLLOWUPS: int = 2
GROUP_CHIME_IN_ENABLED: bool = _parse_bool(os.getenv("GROUP_CHIME_IN_ENABLED", "true"), default=True)
GROUP_CHIME_IN_CHANCE: float = float(os.getenv("GROUP_CHIME_IN_CHANCE", "1.0"))
GROUP_HUMAN_REPLY_COOLDOWN_SECONDS: float = float(os.getenv("GROUP_HUMAN_REPLY_COOLDOWN_SECONDS", "8.0"))
GROUP_CHIME_IN_MIN_WORDS: int = 1

# Bot-to-Bot Anti-Runaway Guardrails (Group Chats)
GROUP_MAX_BOT_EXCHANGE_TURNS: int = 2
GROUP_BOT_REPLY_COOLDOWN_SECONDS: float = 30.0
GROUP_BOT_MAX_REPLIES_PER_HOUR: int = 6

# Bot-to-Bot HTTP Webhook Bridge (Option 2)
BRIDGE_ENABLED: bool = _parse_bool(os.getenv("BRIDGE_ENABLED", "false"), default=False)
BRIDGE_HOST: str = os.getenv("BRIDGE_HOST", "0.0.0.0").strip() or "0.0.0.0"
BRIDGE_PORT: int = int(os.getenv("BRIDGE_PORT", "8765"))
BRIDGE_SECRET: str = os.getenv("BRIDGE_SECRET", "").strip()
PEER_BOT_OUTBOX_URL: str = os.getenv("PEER_BOT_OUTBOX_URL", "").strip()
PEER_BOT_WEBHOOK_URL: str = os.getenv("PEER_BOT_WEBHOOK_URL", "").strip()
PEER_BOT_WEBHOOK_SECRET: str = os.getenv("PEER_BOT_WEBHOOK_SECRET", "").strip() or BRIDGE_SECRET
PEER_BOT_POLL_INTERVAL_SECONDS: float = float(os.getenv("PEER_BOT_POLL_INTERVAL_SECONDS", "5.0"))
_raw_peer_chat = os.getenv("PEER_BOT_CHAT_ID", "").strip()
PEER_BOT_CHAT_ID: int | None = int(_raw_peer_chat) if re.fullmatch(r"-?\d+", _raw_peer_chat) else None

# Storage Paths
DATA_DIR: Path = BASE_DIR / "data"
CHATS_DIR: Path = DATA_DIR / "chats"
SHARED_STREAM_FILE: Path = CHATS_DIR / "shared_stream.json"
GROUPS_FILE: Path = DATA_DIR / "groups.json"
BRIDGE_OVERRIDE_FILE: Path = DATA_DIR / "bridge_override.json"
USERS_FILE: Path = DATA_DIR / "users.json"
TASKS_FILE: Path = DATA_DIR / "daily_tasks.json"
REMINDERS_FILE: Path = DATA_DIR / "reminders.json"
STATE_FILE: Path = DATA_DIR / "state.json"
QUOTA_FILE: Path = DATA_DIR / "quota.json"

# Legacy Root Filenames (for seamless one-time migration)
LEGACY_HISTORY_FILE: Path = BASE_DIR / "evelyn_memory.json"
LEGACY_REMINDERS_FILE: Path = BASE_DIR / "evelyn_reminders.json"
LEGACY_TASKS_FILE: Path = BASE_DIR / "evelyn_daily_tasks.json"
LEGACY_STATE_FILE: Path = BASE_DIR / "evelyn_state.json"

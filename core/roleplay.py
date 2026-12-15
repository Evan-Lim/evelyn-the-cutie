"""Per-chat roleplay mode tracker with automatic inactivity exit."""

from __future__ import annotations

import re
import time
from typing import Any

# Explicit invite or continuation of roleplay
RP_START_PATTERN = re.compile(
    r"\b(role\s*play(?:ing)?|rp|pretend\s+(?:we|you|that|to)|let'?s\s+act)\b",
    re.IGNORECASE,
)

# Asterisk action like *hugs you* or *hands you coffee*
RP_ASTERISK_ACTION_PATTERN = re.compile(r"\*[^*\s][^*\n]{1,60}[^*\s]\*")

# Parenthetical third-person action like (pokes your cheek), (hands you a book), (yawns)
RP_PAREN_ACTION_PATTERN = re.compile(
    r"\(\s*(?:[a-z]{2,15}s\b|hug|poke|pat|boop|yawn|lean|sit|grab|slide|hand|pass|smile|wave|laugh|giggle|blink|stare|nod|sigh|cheer|clap|steal|offer|pour|bring|give|hold|wrap|tuck)\b[^)\n]{0,60}\)",
    re.IGNORECASE,
)

# Explicit exit from roleplay
RP_EXIT_PATTERN = re.compile(
    r"\b(?:stop|end|exit|quit|leave|no\s+more)\s+(?:the\s+)?(?:role\s*play(?:ing)?|rp)\b"
    r"|\bback\s+to\s+normal\b",
    re.IGNORECASE,
)

RP_INACTIVITY_TIMEOUT_SECONDS = 600.0  # 10 minutes without roleplay cues -> auto-exit
RP_MAX_NON_RP_MESSAGES = 3             # 3 normal messages in a row -> auto-exit


class RoleplayTracker:
    """Tracks whether roleplay mode is active per chat and auto-exits when inactive."""

    def __init__(
        self,
        *,
        inactivity_seconds: float = RP_INACTIVITY_TIMEOUT_SECONDS,
        max_non_rp_messages: int = RP_MAX_NON_RP_MESSAGES,
    ) -> None:
        self.inactivity_seconds = inactivity_seconds
        self.max_non_rp_messages = max_non_rp_messages
        self._chats: dict[str, dict[str, Any]] = {}

    def reset(self) -> None:
        self._chats.clear()

    @staticmethod
    def has_rp_cue(text: str) -> bool:
        if not text:
            return False
        return bool(
            RP_START_PATTERN.search(text)
            or RP_ASTERISK_ACTION_PATTERN.search(text)
            or RP_PAREN_ACTION_PATTERN.search(text)
        )

    @staticmethod
    def has_exit_cue(text: str) -> bool:
        return bool(text and RP_EXIT_PATTERN.search(text))

    def update(self, chat_key: str | int, text: str, *, now_mono: float | None = None) -> bool:
        """Updates chat roleplay state from an incoming user message and returns is_active."""
        key = str(chat_key)
        now = time.monotonic() if now_mono is None else now_mono
        state = self._chats.get(key)

        if self.has_exit_cue(text):
            self._chats[key] = {"active": False, "last_rp_mono": 0.0, "non_rp_streak": 0}
            return False

        if self.has_rp_cue(text):
            self._chats[key] = {"active": True, "last_rp_mono": now, "non_rp_streak": 0}
            return True

        if not state or not state.get("active"):
            return False

        # Auto-exit if timed out or user sent several normal non-RP messages in a row
        elapsed = now - float(state.get("last_rp_mono", 0.0))
        non_rp_streak = int(state.get("non_rp_streak", 0)) + 1
        if elapsed > self.inactivity_seconds or non_rp_streak >= self.max_non_rp_messages:
            self._chats[key] = {"active": False, "last_rp_mono": 0.0, "non_rp_streak": 0}
            return False

        state["non_rp_streak"] = non_rp_streak
        return True

    def is_active(self, chat_key: str | int, *, now_mono: float | None = None) -> bool:
        state = self._chats.get(str(chat_key))
        if not state or not state.get("active"):
            return False
        now = time.monotonic() if now_mono is None else now_mono
        if now - float(state.get("last_rp_mono", 0.0)) > self.inactivity_seconds:
            state["active"] = False
            return False
        return True

    @staticmethod
    def mode_hint(active: bool) -> str:
        if active:
            return (
                "[Roleplay Mode: ACTIVE (user invited roleplay). You may use light playful roleplay "
                "and short parentheses actions like (slides a book over) if it fits.]"
            )
        return (
            "[Roleplay Mode: OFF. Reply as normal texting ONLY — do NOT use parentheses roleplay "
            "actions like (smiles) or (yawns).]"
        )


roleplay_tracker = RoleplayTracker()

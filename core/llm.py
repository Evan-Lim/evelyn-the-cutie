"""Gemini client wrapper, group history coalescing, punctuation filter, and multi-bubble sender."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import random
import re
import time
from typing import Any

from google import genai
from google.genai import types
import httpx

from core import config
from core.prompts import DM_SYSTEM_PROMPT, GROUP_SYSTEM_PROMPT
from core.quota import QuotaManager, quota_manager
from core.storage import (
    add_daily_tasks,
    complete_daily_tasks,
    load_daily_tasks,
    load_reminders,
    load_shared_messages,
    save_reminders,
)

logger = logging.getLogger("evelyn.llm")

_CLIENT: genai.Client | None = None


class QuotaExceededError(RuntimeError):
    """Raised when the daily Gemini quota ceiling has been reached."""


class LLMReply(str):
    """String subclass carrying provider/fallback metadata while staying 100% str-compatible."""

    used_gemini_fallback: bool
    provider: str
    model: str

    def __new__(
        cls,
        text: str,
        *,
        used_gemini_fallback: bool = False,
        provider: str = "",
        model: str = "",
    ) -> "LLMReply":
        obj = super().__new__(cls, text)
        obj.used_gemini_fallback = used_gemini_fallback
        obj.provider = provider
        obj.model = model
        return obj


def gemini_fallback_notice(model_name: str | None = None) -> str:
    """Short formal notice sent before the main message ONLY when Evelyn fell back to Gemini."""
    model = (model_name or config.GEMINI_MODEL or "Gemini").strip()
    return f"Fell back to Gemini ({model}) for this reply."


def get_client() -> genai.Client:
    global _CLIENT
    if _CLIENT is None:
        if not config.GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not configured in environment or .env")
        _CLIENT = genai.Client(api_key=config.GEMINI_API_KEY)
    return _CLIENT


EMOJI_PATTERN = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"  # flags
    "\U0001F300-\U0001F5FF"  # symbols & pictographs
    "\U0001F600-\U0001F64F"  # emoticons
    "\U0001F680-\U0001F6FF"  # transport & map
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"  # misc symbols & dingbats
    "\U0000FE0E-\U0000FE0F"  # variation selectors
    "\U0000200D"             # ZWJ
    "\U000020E3"             # combining enclosing keycap
    "]+",
    flags=re.UNICODE,
)

SNAPSHOT_BLOCK_PATTERN = re.compile(
    r"\[LIVE CONTEXT SNAPSHOT[^\]]*\](?:\n[ \t]*- .*)*\n*"
)

CHAT_UPDATE_HINT_PATTERN = re.compile(
    r"\b(remind|reminder|check\s*in|check\s*on|ping|nudge|wake|alarm|"
    r"every\s*day|daily|o'clock|mins?|minutes?|hours?|hrs?|"
    r"tasks?|to-?do|goals?|finish|finished|complete|completed|done\s+with|"
    r"checked\s+off|crossed\s+off|want\s+to|plan(?:ning)?\s+to|need\s+to|going\s+to)\b"
    r"|\b\d{1,2}:\d{2}\b|\bat\s+\d{1,2}\b|\b\d{1,2}\s*(?:am|pm)\b",
    re.IGNORECASE,
)


def strip_snapshot_block(text: str) -> str:
    return SNAPSHOT_BLOCK_PATTERN.sub("", text).strip()


def clean_reply(text: str) -> str:
    """Enforces zero emojis, zero em/en-dashes, zero semicolons, zero prose colons, and no markdown formatting."""
    if not text:
        return ""
    cleaned = EMOJI_PATTERN.sub("", text)
    # Replace em-dash, en-dash, and double-hyphen dash substitutes cleanly with comma
    cleaned = re.sub(r"[ \t]*(?:[\u2014\u2013]|--)[ \t]*", ", ", cleaned)
    # Replace semicolons (ASCII and full-width) cleanly
    cleaned = cleaned.replace(";", ",").replace("\uff1b", "，")
    # Replace prose colons (keeping clock times like 8:00, ratios like 16:9, and URLs like https://)
    cleaned = cleaned.replace("\uff1a", "，")
    cleaned = re.sub(r"(?<!\d):[ \t]*(?=\r?\n|$)", ".", cleaned)
    cleaned = re.sub(r"(?<!\d):(?!(?:\d|//))[ \t]*", ", ", cleaned)
    # Strip markdown bold/italic wrappers and heading markers while keeping plain line breaks
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__(.+?)__", r"\1", cleaned)
    cleaned = re.sub(r"\*([^\s*][^*]*?[^\s*])\*", r"(\1)", cleaned)
    cleaned = re.sub(r"(?m)^[ \t]*#{1,6}[ \t]+", "", cleaned)
    # Clean accidental double punctuation from dash/colon replacement
    cleaned = re.sub(r",\s*,+", ", ", cleaned)
    cleaned = re.sub(r"([.!?])\s*,+", r"\1", cleaned)
    # Strip any accidentally echoed internal bracket tags
    cleaned = re.sub(r"!?\[\s*(?:CROSS-CHAT|REPLY ONLY|ROLEPLAY MODE|CURRENT CHAT|KNOWN CHATS)[^\]]*\]", "", cleaned, flags=re.IGNORECASE)
    # Collapse horizontal whitespace per line while preserving newlines
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in cleaned.splitlines()]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = re.sub(r"^,\s+", "", cleaned)
    return cleaned.strip()


def split_bubbles(text: str, max_bubbles: int | None = None) -> list[str]:
    """Splits a model response on || into clean consecutive bubbles (capped at max_bubbles)."""
    if not text:
        return []
    cap = config.MAX_BUBBLES if max_bubbles is None else max_bubbles
    raw_parts = [clean_reply(part) for part in text.split("||")]
    parts = [p for p in raw_parts if p]
    if not parts:
        return []
    if len(parts) > cap:
        head = parts[: cap - 1]
        tail = " ".join(parts[cap - 1 :])
        parts = head + [tail]
    return parts


def clean_for_history(text: str, max_bubbles: int | None = None) -> str:
    """Cleans each bubble while preserving || so history reinforces multi-bubble texting."""
    bubbles = split_bubbles(text, max_bubbles=max_bubbles)
    return " || ".join(bubbles).strip()


# ==============================================================================
# CROSS-CHAT ROUTING PARSER ([[SEND:dm]] / [[SEND:group:<chat_id>]])
# ==============================================================================
SEND_DIRECTIVE_PATTERN = re.compile(r"\[\[\s*SEND\s*:\s*([^\]]+?)\s*\]\]", re.IGNORECASE)

# Past-tense/complaint/negation questions should stay in current chat (never re-send to a group!)
CROSS_CHAT_NEGATION_PATTERN = re.compile(
    r"\b(?:why\s+did\s+you|did\s+you\s+(?:just\s+)?(?:send|post|leak|reply)|don'?t|do\s+not|never|stop)\b",
    re.IGNORECASE,
)

CROSS_CHAT_DM_PATTERN = re.compile(
    r"\b(?:(?:in|to|into)\s+(?:the\s+)?(?:dm|dms|private(?:\s+chat)?)|dm\s+me)\b",
    re.IGNORECASE,
)

CROSS_CHAT_GROUP_PHRASE_PATTERN = re.compile(
    r"(?:\b(?:in|to|into)\s+(?:the\s+)?|\b)([a-z0-9\u4e00-\u9fff]+)\s+group\b",
    re.IGNORECASE,
)


def detect_explicit_cross_chat_target(
    text: str,
    known_groups: dict[str, dict[str, Any]],
    *,
    current_chat_id: int | None = None,
) -> tuple[int, str, str] | None:
    """
    Deterministically detects if the Owner explicitly named a target group or DM
    to send/reply into, returning (chat_id, chat_type, chat_label) or None.
    - Ignores meta-questions/negations like "why did you send this to the space group".
    - Catches natural phrasings like:
        "in the space group teach darthstorm..."
        "to darthstorm space group"
        "reply to wen feng in the ai group"
        "reply in dm"
    """
    if not text or not text.strip():
        return None
    if CROSS_CHAT_NEGATION_PATTERN.search(text):
        return None

    lower = text.lower()

    # 1) Explicit DM request (useful when Owner is talking inside a group)
    if CROSS_CHAT_DM_PATTERN.search(text) and current_chat_id != config.OWNER_USER_ID:
        return (config.OWNER_USER_ID, "dm", "DM")

    # 2) Direct full group title match (e.g. "AI测试聊天区" or "the space but its on telegram")
    for info in known_groups.values():
        cid = int(info.get("chat_id", 0))
        if cid == current_chat_id:
            continue
        if config.ALLOWED_GROUP_IDS and cid not in config.ALLOWED_GROUP_IDS:
            continue
        title = (info.get("title") or "").strip()
        if title and title.lower() in lower:
            return (cid, "group", f"Group: {title}")

    # 3) "<keyword> group" phrase (e.g., "space group", "ai group", "physics group")
    for m in CROSS_CHAT_GROUP_PHRASE_PATTERN.finditer(text):
        kw = m.group(1).strip().lower()
        if kw in ("the", "a", "this", "that", "my", "our", "another", "diff", "different", "other"):
            continue
        for info in known_groups.values():
            cid = int(info.get("chat_id", 0))
            if cid == current_chat_id:
                continue
            if config.ALLOWED_GROUP_IDS and cid not in config.ALLOWED_GROUP_IDS:
                continue
            title = (info.get("title") or "").strip()
            title_tokens = set(re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", title.lower()))
            if kw in title_tokens or kw in title.lower():
                return (cid, "group", f"Group: {title}")

    return None


CROSS_CHAT_FOLLOWUP_SEND_PATTERN = re.compile(
    r"\b(?:(?:re)?send|post|drop|say|tell)\s+(?:it|that|this)(?:\s+again)?\b",
    re.IGNORECASE,
)


def is_cross_chat_followup_send(text: str) -> bool:
    """Matches short follow-ups like 'send it', 'send it again', 'post that again'."""
    if not text or CROSS_CHAT_NEGATION_PATTERN.search(text):
        return False
    return bool(CROSS_CHAT_FOLLOWUP_SEND_PATTERN.search(text))


def wants_cross_chat_routing(
    text: str,
    known_groups: dict[str, dict[str, Any]],
    *,
    current_chat_id: int | None = None,
) -> bool:
    """Returns True ONLY when the Owner explicitly targets another chat."""
    return detect_explicit_cross_chat_target(
        text, known_groups, current_chat_id=current_chat_id
    ) is not None


def build_other_chats_memory(
    messages: list[dict[str, Any]],
    *,
    current_chat_id: int,
    current_chat_type: str,
    max_lines: int = 8,
) -> str:
    """
    Extracts compact background context from OTHER chats so Evelyn can continue a convo
    with Evan anywhere without mixing Group A's banter into Group B's active thread:
    - In DM: includes recent messages from all groups (so DM knows what happened in groups).
    - In a Group: includes ONLY recent DM messages with Evan (never leaks Group A into Group B).
    """
    relevant: list[str] = []
    for entry in messages:
        cid = entry.get("chat_id")
        if cid == current_chat_id:
            continue
        if current_chat_type == "group" and entry.get("chat_type") != "dm":
            continue
        text = (entry.get("text") or "").strip()
        if not text:
            continue
        if entry.get("role") == "evelyn":
            clabel = (entry.get("chat_label") or "Other").strip()
            tlabel = (entry.get("time_label") or "").strip()
            prefix = f"[{clabel} | {tlabel} | Evelyn]" if tlabel else f"[{clabel} | Evelyn]"
            relevant.append(f"{prefix}: {text}")
        else:
            relevant.append(format_stream_message_line(entry))

    if not relevant:
        return ""
    return "\n".join(relevant[-max_lines:])


def _resolve_send_target(
    raw_target: str,
    *,
    known_groups: dict[str, dict[str, Any]],
) -> tuple[int, str, str] | None:
    """Resolves a target string like 'dm', 'group:-100123', or a group title."""
    target = raw_target.strip().strip('"').strip("'")
    lower = target.lower()
    if lower in ("dm", "private", "evan", f"dm:{config.OWNER_USER_ID}"):
        return (config.OWNER_USER_ID, "dm", "DM")

    if lower.startswith("group:"):
        candidate = target.split(":", 1)[1].strip().strip('"').strip("'")
    else:
        candidate = target

    # 1) Direct numeric chat_id match
    if re.fullmatch(r"-?\d+", candidate):
        cid = int(candidate)
        if cid == config.OWNER_USER_ID:
            return (config.OWNER_USER_ID, "dm", "DM")
        if config.ALLOWED_GROUP_IDS and cid not in config.ALLOWED_GROUP_IDS:
            return None
        info = known_groups.get(str(cid))
        if info:
            title = info.get("title") or f"Group {cid}"
            return (cid, "group", f"Group: {title}")
        return None

    # 2) Case-insensitive title match (exact first, then substring)
    cand_lower = candidate.lower()
    if not cand_lower:
        return None
    for info in known_groups.values():
        cid = int(info.get("chat_id", 0))
        if config.ALLOWED_GROUP_IDS and cid not in config.ALLOWED_GROUP_IDS:
            continue
        title = (info.get("title") or "").strip()
        if title.lower() == cand_lower:
            return (cid, "group", f"Group: {title}")
    for info in known_groups.values():
        cid = int(info.get("chat_id", 0))
        if config.ALLOWED_GROUP_IDS and cid not in config.ALLOWED_GROUP_IDS:
            continue
        title = (info.get("title") or "").strip()
        if title and (cand_lower in title.lower() or title.lower() in cand_lower):
            return (cid, "group", f"Group: {title}")
    return None


def parse_routed_messages(
    raw_text: str,
    *,
    default_chat_id: int,
    default_chat_type: str,
    default_chat_label: str,
    known_groups: dict[str, dict[str, Any]],
    allow_cross_chat: bool,
) -> list[tuple[int, str, str, str]]:
    """
    Parses optional [[SEND:...]] directives from Evelyn's output into
    [(chat_id, chat_type, chat_label, message_text), ...].
    - Always strips any [[SEND:...]] markup so raw tags are never sent to Telegram.
    - When allow_cross_chat is False (non-owner group member), restricts delivery strictly
      to the current default chat.
    """
    if not raw_text or not raw_text.strip():
        return []

    matches = list(SEND_DIRECTIVE_PATTERN.finditer(raw_text))
    if not matches:
        return [(default_chat_id, default_chat_type, default_chat_label, raw_text.strip())]

    if not allow_cross_chat:
        stripped = SEND_DIRECTIVE_PATTERN.sub("", raw_text).strip()
        if not stripped:
            return []
        return [(default_chat_id, default_chat_type, default_chat_label, stripped)]

    routed: list[tuple[int, str, str, str]] = []

    # Any text before the first directive belongs to the current default chat
    leading = raw_text[: matches[0].start()].strip()
    if leading:
        routed.append((default_chat_id, default_chat_type, default_chat_label, leading))

    for i, m in enumerate(matches):
        seg_start = m.end()
        seg_end = matches[i + 1].start() if i + 1 < len(matches) else len(raw_text)
        seg_text = raw_text[seg_start:seg_end].strip()
        if not seg_text:
            continue
        resolved = _resolve_send_target(m.group(1), known_groups=known_groups)
        if resolved is None:
            logger.warning("Ignoring unknown or disallowed SEND target: %s", m.group(1))
            continue
        cid, ctype, clabel = resolved
        routed.append((cid, ctype, clabel, seg_text))

    return routed


async def send_bubbles(
    bot,
    chat_id: int,
    text: str,
    *,
    reply_to_message_id: int | None = None,
    max_bubbles: int | None = None,
    used_gemini_fallback: bool | None = None,
    fallback_model: str | None = None,
) -> str:
    """Sends 1..max_bubbles natural Telegram messages with typing pauses between bubbles.

    When ``used_gemini_fallback`` is True (or carried on an LLMReply), sends a brief
    fallback notice message right before the first main bubble without including it
    in the returned text (so chat history stays clean).
    """
    bubbles = split_bubbles(text, max_bubbles=max_bubbles)
    if not bubbles:
        return ""

    fell_back = (
        used_gemini_fallback
        if used_gemini_fallback is not None
        else bool(getattr(text, "used_gemini_fallback", False))
    )
    if fell_back:
        notice_model = fallback_model or getattr(text, "model", "") or config.GEMINI_MODEL
        notice_kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "text": gemini_fallback_notice(notice_model),
        }
        if reply_to_message_id is not None:
            notice_kwargs["reply_to_message_id"] = reply_to_message_id
        await bot.send_message(**notice_kwargs)

    for idx, bubble in enumerate(bubbles):
        if idx > 0:
            try:
                await bot.send_chat_action(chat_id=chat_id, action="typing")
            except Exception:
                pass
            await asyncio.sleep(random.uniform(0.6, 1.1))

        for start in range(0, len(bubble), 4000):
            chunk = bubble[start : start + 4000]
            kwargs: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if not fell_back and idx == 0 and start == 0 and reply_to_message_id is not None:
                kwargs["reply_to_message_id"] = reply_to_message_id
            await bot.send_message(**kwargs)

    return " ".join(bubbles)


# ==============================================================================
# SHARED CROSS-CHAT HISTORY COALESCING (STRICT ALTERNATION)
# ==============================================================================
def format_stream_message_line(entry: dict[str, Any]) -> str:
    """Formats a single message with chat location (DM vs Group), speaker, role, and reply-to."""
    chat_label = (entry.get("chat_label") or "").strip()
    time_label = (entry.get("time_label") or "").strip()
    speaker = entry.get("speaker") or "Someone"
    username = (entry.get("username") or "").lstrip("@").strip()
    role = entry.get("role") or "member"
    role_tag = "owner, she/her" if role == "owner" else role

    if username:
        who = f"{speaker} (@{username}, {role_tag})"
    else:
        who = f"{speaker} ({role_tag})"

    meta_parts = [p for p in (chat_label, time_label, who) if p]
    prefix = f"[{' | '.join(meta_parts)}]"

    reply_to = entry.get("reply_to")
    if isinstance(reply_to, dict) and reply_to.get("speaker"):
        target = reply_to["speaker"]
        snippet = (reply_to.get("snippet") or "").strip()
        if snippet:
            prefix += f' (replying to {target}: "{snippet}")'
        else:
            prefix += f" (replying to {target})"

    body = (entry.get("text") or "").strip()
    return f"{prefix}: {body}"


# Backwards-compatible alias
format_group_message_line = format_stream_message_line


def build_shared_gemini_history(
    messages: list[dict[str, Any]],
    *,
    max_messages: int | None = None,
    max_chars: int | None = None,
) -> list[types.Content]:
    """
    Converts raw chronological messages (DM + groups) into a strictly alternating Gemini history.
    - Consecutive non-Evelyn messages are merged into a single role='user' Content block.
    - Evelyn messages map to role='model' (consecutive ones merged if any).
    - Enforces a character budget (default config.MAX_CONTEXT_CHARS) so long replies never bloat payloads.
    - Guarantees the first element is always role='user'.
    """
    limit = config.MAX_SHARED_CONTEXT_MESSAGES if max_messages is None else max_messages
    window = messages[-limit:] if limit > 0 else list(messages)

    char_budget = config.MAX_CONTEXT_CHARS if max_chars is None else max_chars
    if char_budget > 0 and len(window) > 4:
        trimmed: list[dict[str, Any]] = []
        used_chars = 0
        for entry in reversed(window):
            entry_len = len((entry.get("text") or "").strip()) + 64
            if trimmed and len(trimmed) >= 4 and (used_chars + entry_len) > char_budget:
                break
            trimmed.append(entry)
            used_chars += entry_len
        window = list(reversed(trimmed))

    coalesced: list[tuple[str, list[str]]] = []
    for entry in window:
        text = (entry.get("text") or "").strip()
        if not text:
            continue
        is_model = entry.get("role") == "evelyn"
        gemini_role = "model" if is_model else "user"
        line = text if is_model else format_stream_message_line(entry)

        if coalesced and coalesced[-1][0] == gemini_role:
            coalesced[-1][1].append(line)
        else:
            coalesced.append((gemini_role, [line]))

    # Gemini history must begin with a user turn
    while coalesced and coalesced[0][0] != "user":
        coalesced.pop(0)

    return [
        types.Content(
            role=role,
            parts=[types.Part.from_text(text="\n".join(lines))],
        )
        for role, lines in coalesced
    ]


# Backwards-compatible alias
build_group_gemini_history = build_shared_gemini_history


def _split_history_and_prompt(
    coalesced: list[types.Content],
    extra_sections: list[str],
) -> tuple[list[types.Content], str]:
    """
    Splits a strictly alternating history into (prior_history, final_user_prompt)
    so prior_history is empty or ends in role='model', and send_message(final_user_prompt)
    always produces valid alternation.
    """
    sections: list[str] = []
    if coalesced and coalesced[-1].role == "user":
        prior_history = coalesced[:-1]
        latest_text = (coalesced[-1].parts[0].text or "").strip()
        if latest_text:
            sections.append(latest_text)
    else:
        prior_history = list(coalesced)

    for sec in extra_sections:
        if sec and sec.strip():
            sections.append(sec.strip())

    return prior_history, "\n\n".join(sections)


# ==============================================================================
# PROVIDER DISPATCH (OPENAI-COMPATIBLE CHAT COMPLETIONS OR GEMINI)
# ==============================================================================
def build_openai_messages(
    system_instruction: str,
    prior_history: list[types.Content],
    current_prompt: str,
) -> list[dict[str, str]]:
    """Converts internal system instruction + alternating history into OpenAI messages."""
    msgs: list[dict[str, str]] = []
    if system_instruction:
        msgs.append({"role": "system", "content": system_instruction})

    for item in prior_history:
        text = "".join((p.text or "") for p in (item.parts or [])).strip()
        if not text:
            continue
        role = "assistant" if item.role == "model" else "user"
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + text
        else:
            msgs.append({"role": role, "content": text})

    if current_prompt.strip():
        if msgs and msgs[-1]["role"] == "user":
            msgs[-1]["content"] += "\n\n" + current_prompt.strip()
        else:
            msgs.append({"role": "user", "content": current_prompt.strip()})

    return msgs


DEEP_THINK_EXPLICIT_PATTERN = re.compile(
    r"\b(think\s+(?:longer|deeply|hard|carefully|through)|reason\s+(?:through|about|carefully)|"
    r"deep\s+dive|take\s+your\s+time|step\s+by\s+step|derive|prove|proof|rigorous(?:ly)?)\b"
    r"|(?:仔细想|慢慢想|认真想|深入|推导|证明)",
    re.IGNORECASE,
)

DEEP_THINK_TOPIC_PATTERN = re.compile(
    r"\b(physics|quantum|relativity|thermodynamics?|entropy|calculus|integral|integrating|derivative|"
    r"differential|eigenvalue|eigenvector|fourier|laplace|maxwell|impedance|circuit|transistor|"
    r"semiconductor|shannon|nyquist|theorem|paradox|consciousness|philosophy|epistemology|ethics|"
    r"algorithm|complexity|architecture|neuroscience|biology|chemistry|astronomy|astrophysics|"
    r"cosmology|probability|statistics|bayesian|mechanism|hypothesis|information\s+theory|"
    r"neural\s+net|logarithm|natural\s+log|why\s+does|how\s+does|what\s+if\s+we)\b"
    r"|(?:物理|量子|微积分|电路|热力学|哲学|意识|算法|定理|公式|概率|神经|相对论)",
    re.IGNORECASE,
)


def should_think_longer(text: str) -> bool:
    """
    Returns True when a message warrants deeper reasoning (reasoning_effort='high'):
    - Explicit request to think longer / derive / prove / deep dive
    - Scientific, mathematical, engineering, or philosophical inquiry
    - Longer multi-part or thoughtful question (>=140 chars with a question mark)
    """
    if not text or not text.strip():
        return False
    cleaned = text.strip()
    if DEEP_THINK_EXPLICIT_PATTERN.search(cleaned):
        return True
    if DEEP_THINK_TOPIC_PATTERN.search(cleaned) and (len(cleaned) >= 24 or "?" in cleaned or "？" in cleaned):
        return True
    if len(cleaned) >= 140 and ("?" in cleaned or "？" in cleaned):
        return True
    return False


def _call_openai_chat_sync(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.85,
    json_mode: bool = False,
    reasoning_effort: str | None = None,
) -> str:
    if not config.LLM_API_KEY:
        raise RuntimeError("LLM_API_KEY is not configured in environment or .env")
    url = f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.LLM_API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": "EvelynBot/1.0",
    }
    payload: dict[str, Any] = {
        "model": config.LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

    timeout_sec = 120.0 if reasoning_effort == "high" else 60.0
    retryable_statuses = {429, 500, 502, 503, 504}
    max_attempts = 3
    last_exc: Exception | None = None
    data: dict[str, Any] = {}

    with httpx.Client(timeout=timeout_sec) as http:
        for attempt in range(1, max_attempts + 1):
            try:
                resp = http.post(url, headers=headers, json=payload)
                if resp.status_code == 400 and (json_mode or reasoning_effort):
                    # Fallback if a relay/model rejects response_format or reasoning_effort
                    payload.pop("response_format", None)
                    payload.pop("reasoning_effort", None)
                    resp = http.post(url, headers=headers, json=payload)

                if resp.status_code in retryable_statuses and attempt < max_attempts:
                    retry_after_raw = (resp.headers.get("Retry-After") or "").strip()
                    try:
                        delay = min(8.0, max(1.0, float(retry_after_raw)))
                    except ValueError:
                        delay = float(2 * attempt)
                    logger.warning(
                        "OpenAI model (%s) returned HTTP %s on attempt %d/%d; retrying in %.1fs (%s)",
                        config.LLM_MODEL,
                        resp.status_code,
                        attempt,
                        max_attempts,
                        delay,
                        (resp.text or "")[:160].replace("\n", " "),
                    )
                    time.sleep(delay)
                    continue

                if resp.status_code >= 400:
                    snippet = (resp.text or "")[:200].replace("\n", " ")
                    raise RuntimeError(
                        f"HTTP {resp.status_code} from {url}: {snippet}"
                    )
                data = resp.json()
                last_exc = None
                break
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < max_attempts:
                    delay = float(2 * attempt)
                    logger.warning(
                        "OpenAI model (%s) transport/timeout error on attempt %d/%d (%s); retrying in %.1fs",
                        config.LLM_MODEL,
                        attempt,
                        max_attempts,
                        exc,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise

    if last_exc is not None:
        raise last_exc

    choices = data.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        return "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        ).strip()
    return str(content or "").strip()


def _call_gemini_chat_sync(
    *,
    system_instruction: str,
    prior_history: list[types.Content],
    current_prompt: str,
    temperature: float = 0.70,
) -> str:
    client = get_client()
    chat = client.chats.create(
        model=config.GEMINI_MODEL,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
        ),
        history=prior_history,
    )
    response = chat.send_message(current_prompt)
    return (response.text or "").strip()


def _generate_chat_reply_sync(
    *,
    system_instruction: str,
    prior_history: list[types.Content],
    current_prompt: str,
    temperature: float = 0.70,
    reasoning_effort: str | None = None,
) -> LLMReply:
    if config.LLM_PROVIDER == "openai":
        msgs = build_openai_messages(system_instruction, prior_history, current_prompt)
        try:
            text = _call_openai_chat_sync(
                msgs,
                temperature=temperature,
                json_mode=False,
                reasoning_effort=reasoning_effort,
            )
            if text:
                return LLMReply(
                    text,
                    used_gemini_fallback=False,
                    provider="openai",
                    model=config.LLM_MODEL,
                )
            raise RuntimeError("Primary OpenAI-compatible provider returned empty content")
        except Exception as exc:
            if not config.GEMINI_API_KEY:
                raise
            logger.warning(
                "Primary OpenAI model (%s) failed (%s); falling back to Gemini (%s)",
                config.LLM_MODEL,
                exc,
                config.GEMINI_MODEL,
            )
            fallback_text = _call_gemini_chat_sync(
                system_instruction=system_instruction,
                prior_history=prior_history,
                current_prompt=current_prompt,
                temperature=temperature,
            )
            return LLMReply(
                fallback_text,
                used_gemini_fallback=True,
                provider="gemini",
                model=config.GEMINI_MODEL,
            )

    text = _call_gemini_chat_sync(
        system_instruction=system_instruction,
        prior_history=prior_history,
        current_prompt=current_prompt,
        temperature=temperature,
    )
    return LLMReply(
        text,
        used_gemini_fallback=False,
        provider="gemini",
        model=config.GEMINI_MODEL,
    )


# ==============================================================================
# OWNER DM LLM CALLS (ACTIVE DM THREAD + RECENT GROUP MEMORY + PRIVATE CONTEXT)
# ==============================================================================
def _ask_dm_gemini_sync(
    prompt: str = "",
    *,
    messages: list[dict[str, Any]] | None = None,
    current_chat_id: int | None = None,
    background_context: str = "",
    reasoning_effort: str | None = None,
) -> str:
    stream = load_shared_messages() if messages is None else messages
    dm_cid = config.OWNER_USER_ID if current_chat_id is None else current_chat_id

    # Keep active chat history strictly scoped to DM so group chatter never hijacks the thread
    dm_only = [m for m in stream if m.get("chat_id") == dm_cid or m.get("chat_type") == "dm"]
    other_memory = build_other_chats_memory(
        stream, current_chat_id=dm_cid, current_chat_type="dm", max_lines=10
    )

    coalesced = build_shared_gemini_history(dm_only)

    extra: list[str] = []
    if prompt:
        extra.append(prompt)
    extra.append("[CURRENT CHAT: Private DM with Evan (owner, she/her).]")

    prior_history, current_prompt = _split_history_and_prompt(coalesced, extra)
    if not current_prompt:
        return ""

    sys_parts = [DM_SYSTEM_PROMPT]
    if other_memory:
        sys_parts.append(
            "[RECENT MEMORY FROM GROUP CHATS - AWARENESS ONLY, YOU ARE CURRENTLY IN PRIVATE DM WITH EVAN]\n"
            f"{other_memory}"
        )
    if background_context:
        sys_parts.append(
            "[BACKGROUND CONTEXT - SILENT AWARENESS ONLY, DO NOT RECITE OR BRING UP UNLESS RELEVANT]\n"
            f"{background_context}"
        )

    return _generate_chat_reply_sync(
        system_instruction="\n\n".join(sys_parts),
        prior_history=prior_history,
        current_prompt=current_prompt,
        temperature=0.70,
        reasoning_effort=reasoning_effort,
    )


async def ask_dm_gemini(
    prompt: str = "",
    *,
    messages: list[dict[str, Any]] | None = None,
    current_chat_id: int | None = None,
    background_context: str = "",
    reasoning_effort: str | None = None,
    qm: QuotaManager | None = None,
) -> str:
    manager = qm or quota_manager
    allowed = await manager.acquire("dm", wait_for_rpm=True)
    if not allowed:
        raise QuotaExceededError("Daily API quota reached for DM.")
    return await asyncio.to_thread(
        _ask_dm_gemini_sync,
        prompt,
        messages=messages,
        current_chat_id=current_chat_id,
        background_context=background_context,
        reasoning_effort=reasoning_effort,
    )


# ==============================================================================
# GROUP LLM CALLS (SCOPED TO CURRENT GROUP + COMPACT DM CONTINUITY, ZERO AUTUMN DATA)
# ==============================================================================
def _ask_group_gemini_sync(
    messages: list[dict[str, Any]],
    *,
    current_chat_id: int | None = None,
    participant_directory: str = "",
    trigger_note: str = "",
    reasoning_effort: str | None = None,
) -> str:
    if current_chat_id is not None:
        group_only = [m for m in messages if m.get("chat_id") == current_chat_id]
        dm_memory = build_other_chats_memory(
            messages, current_chat_id=current_chat_id, current_chat_type="group", max_lines=6
        )
    else:
        group_only = messages
        dm_memory = ""

    coalesced = build_shared_gemini_history(group_only)
    if not coalesced:
        return ""

    extra: list[str] = []
    if participant_directory:
        extra.append(f"[GROUP PARTICIPANTS]\n{participant_directory}")
    if trigger_note:
        extra.append(trigger_note)

    prior_history, current_prompt = _split_history_and_prompt(coalesced, extra)
    if not current_prompt:
        return ""

    sys_instruction = GROUP_SYSTEM_PROMPT
    if dm_memory:
        sys_instruction = (
            f"{GROUP_SYSTEM_PROMPT}\n\n"
            "[RECENT DM CONTINUITY WITH EVAN - QUIET BACKGROUND ONLY, DO NOT BLURT OUT UNLESS EVAN CONTINUES IT]\n"
            f"{dm_memory}"
        )

    return _generate_chat_reply_sync(
        system_instruction=sys_instruction,
        prior_history=prior_history,
        current_prompt=current_prompt,
        temperature=0.70,
        reasoning_effort=reasoning_effort,
    )


async def ask_group_gemini(
    messages: list[dict[str, Any]],
    *,
    current_chat_id: int | None = None,
    participant_directory: str = "",
    trigger_note: str = "",
    is_chime_in: bool = False,
    reasoning_effort: str | None = None,
    qm: QuotaManager | None = None,
) -> str | None:
    manager = qm or quota_manager
    lane = "group_chime" if is_chime_in else "group"
    allowed = await manager.acquire(lane, wait_for_rpm=not is_chime_in)
    if not allowed:
        return None
    return await asyncio.to_thread(
        _ask_group_gemini_sync,
        messages,
        current_chat_id=current_chat_id,
        participant_directory=participant_directory,
        trigger_note=trigger_note,
        reasoning_effort=reasoning_effort,
    )


# ==============================================================================
# DM-ONLY REMINDER & DAILY TASK EXTRACTOR
# ==============================================================================
def _is_valid_hhmm(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return False
    hh, mm = value[:2], value[3:]
    return hh.isdigit() and mm.isdigit() and 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59


def _extract_chat_updates_sync(user_message: str, now: datetime) -> None:
    today_str = now.strftime("%Y-%m-%d")
    current_tasks = load_daily_tasks(today_str)
    task_summary = (
        ", ".join(t["text"] for t in current_tasks if not t.get("done"))
        if current_tasks
        else "None"
    )

    extractor_prompt = (
        f"Current date and time: {now.strftime('%Y-%m-%d %H:%M (%A)')}.\n"
        f"Current open daily tasks for today: {task_summary}\n"
        f'User message: "{user_message}"\n\n'
        "Extract ONLY what the user explicitly stated in this message and return a JSON object with three keys:\n"
        '1. "reminders": array of {"time": "HH:MM" (24-hour), "reason": "short text", "recurring": true/false}. '
        "Include an item ONLY if the user explicitly asked to be checked on or reminded at a specific time (or in X minutes/hours, or daily). Otherwise [].\n"
        '2. "add_tasks": array of short strings for daily tasks the user explicitly says they want to complete today. Otherwise [].\n'
        '3. "complete_tasks": array of strings matching any current open daily task the user explicitly says they finished/completed. Otherwise [].\n'
        "Return ONLY raw JSON."
    )

    try:
        if config.LLM_PROVIDER == "openai":
            raw_json = _call_openai_chat_sync(
                [{"role": "user", "content": extractor_prompt}],
                temperature=0.1,
                json_mode=True,
            )
            cleaned = (raw_json or "{}").strip()
        else:
            client = get_client()
            res = client.models.generate_content(
                model=config.GEMINI_MODEL,
                contents=extractor_prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            cleaned = (res.text or "{}").strip()
        cleaned = cleaned.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            return

        new_reminders = parsed.get("reminders", [])
        if isinstance(new_reminders, list) and new_reminders:
            reminders = load_reminders()
            added_any = False
            for item in new_reminders:
                if isinstance(item, dict) and _is_valid_hhmm(item.get("time", "")):
                    reminders.append(
                        {
                            "time": item["time"],
                            "reason": str(item.get("reason", "Check-in")).strip() or "Check-in",
                            "recurring": bool(item.get("recurring", False)),
                            "last_triggered_date": "",
                        }
                    )
                    added_any = True
            if added_any:
                save_reminders(reminders)

        new_tasks = parsed.get("add_tasks", [])
        if isinstance(new_tasks, list) and new_tasks:
            clean_titles = [str(t).strip() for t in new_tasks if str(t).strip()]
            if clean_titles:
                add_daily_tasks(today_str, clean_titles)

        done_tasks = parsed.get("complete_tasks", [])
        if isinstance(done_tasks, list) and done_tasks:
            clean_done = [str(t).strip() for t in done_tasks if str(t).strip()]
            if clean_done:
                complete_daily_tasks(today_str, clean_done)

    except Exception as exc:
        logger.warning("Chat update extraction skipped: %s", exc)


async def extract_chat_updates(
    user_message: str,
    now: datetime,
    *,
    qm: QuotaManager | None = None,
) -> None:
    """DM-only conditional reminder & daily task extractor."""
    if not CHAT_UPDATE_HINT_PATTERN.search(user_message):
        return
    manager = qm or quota_manager
    allowed = await manager.acquire("dm", wait_for_rpm=False)
    if not allowed:
        logger.info("Skipping chat update extraction due to quota guard")
        return
    await asyncio.to_thread(_extract_chat_updates_sync, user_message, now)

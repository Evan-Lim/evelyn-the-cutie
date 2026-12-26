"""Group & Supergroup handlers with user differentiation, passive buffering, and hard privacy firewall.

HARD PRIVACY FIREWALL:
This module MUST NEVER import supabase_client, DM history, daily tasks, or reminders.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import logging
import random
import re
import time
from typing import Any

from telegram import Message, Update
from telegram.ext import ContextTypes

from core import config
from core.bridge import notify_peer_bot
from core.llm import (
    ask_group_gemini,
    clean_for_history,
    clean_reply,
    detect_explicit_cross_chat_target,
    parse_routed_messages,
    send_bubbles,
    should_think_longer,
)
from core.quota import quota_manager
from core.roleplay import roleplay_tracker
from core.storage import (
    append_shared_message,
    format_known_chats_block,
    get_chat_lock,
    get_participant_directory,
    load_groups,
    upsert_group,
    upsert_user,
)

logger = logging.getLogger("evelyn.group")

NAME_TRIGGER_PATTERN = re.compile(r"\b(evelyn|evie)\b", re.IGNORECASE)

# In-memory per-group ephemeral trigger state (cooldowns & short active follow-up threads)
_GROUP_RUNTIME: dict[int, dict[str, Any]] = {}


def _get_group_runtime(chat_id: int) -> dict[str, Any]:
    rt = _GROUP_RUNTIME.get(chat_id)
    if rt is None:
        rt = {
            "last_reply_mono": 0.0,
            "last_target_user_id": None,
            "consecutive_followups": 0,
            "consecutive_bot_replies": 0,
            "last_bot_reply_mono": 0.0,
            "bot_reply_timestamps": deque(),
        }
        _GROUP_RUNTIME[chat_id] = rt
    return rt


def _prune_hourly_bot_replies(runtime: dict[str, Any], now_mono: float) -> deque:
    ts_deque = runtime.setdefault("bot_reply_timestamps", deque())
    cutoff = now_mono - 3600.0
    while ts_deque and ts_deque[0] <= cutoff:
        ts_deque.popleft()
    return ts_deque


def reset_group_runtime() -> None:
    """Helper for unit tests to clear ephemeral cooldown/thread state."""
    _GROUP_RUNTIME.clear()


def _extract_non_text_placeholder(message: Message) -> str | None:
    if message.sticker:
        return "[sent a sticker]"
    if message.photo:
        return "[sent a photo]"
    if message.voice:
        return "[sent a voice note]"
    if message.video_note:
        return "[sent a video message]"
    if message.animation:
        return "[sent a gif]"
    if message.video:
        return "[sent a video]"
    if message.audio:
        return "[sent an audio clip]"
    if message.document:
        return "[sent a file]"
    if message.poll:
        return "[started a poll]"
    return None


def _extract_reply_context(
    message: Message,
    bot_id: int | None,
) -> dict[str, str] | None:
    replied = message.reply_to_message
    if not replied or not replied.from_user:
        return None
    r_user = replied.from_user
    if bot_id is not None and r_user.id == bot_id:
        target_speaker = "Evelyn"
    else:
        target_speaker = (r_user.first_name or r_user.username or f"User {r_user.id}").strip()

    raw_snippet = (replied.text or replied.caption or "").strip().replace("\n", " ")
    if not raw_snippet:
        placeholder = _extract_non_text_placeholder(replied)
        raw_snippet = placeholder or ""
    snippet = raw_snippet[:300] + ("..." if len(raw_snippet) > 300 else "")
    return {"speaker": target_speaker, "snippet": snippet}


def decide_group_trigger(
    *,
    text: str,
    sender_id: int,
    sender_is_bot: bool = False,
    bot_id: int | None,
    bot_username: str,
    reply_to_user_id: int | None,
    runtime: dict[str, Any],
    now_mono: float,
    rng: random.Random | None = None,
    can_chime_quota: bool = True,
) -> tuple[str | None, bool]:
    """
    Deterministic Python trigger evaluator for group messages.
    Returns (trigger_reason, is_organic_chime_in):
      - ("mention", False)
      - ("reply_to_bot", False)
      - ("name", False)
      - ("followup", False)
      - ("chime_in", True)
      - (None, False) -> buffer silently, 0 API calls
    """
    elapsed_since_reply = now_mono - float(runtime.get("last_reply_mono", 0.0))

    # 1) Direct @mention
    is_mention = bool(
        bot_username and re.search(rf"@{re.escape(bot_username)}\b", text, re.IGNORECASE)
    )
    # 2) Direct reply to Evelyn's previous message
    is_reply_to_bot = bool(bot_id is not None and reply_to_user_id == bot_id)
    # 3) Addressed by name ("Evelyn" / "Evie")
    is_name_call = bool(NAME_TRIGGER_PATTERN.search(text))

    # Other bots: allowed to banter, strictly gated by silent anti-runaway caps
    if sender_is_bot:
        if not can_chime_quota:
            return None, False
        if int(runtime.get("consecutive_bot_replies", 0)) >= config.GROUP_MAX_BOT_EXCHANGE_TURNS:
            return None, False
        elapsed_since_bot = now_mono - float(runtime.get("last_bot_reply_mono", 0.0))
        if (
            runtime.get("last_bot_reply_mono", 0.0) > 0.0
            and elapsed_since_bot < config.GROUP_BOT_REPLY_COOLDOWN_SECONDS
        ):
            return None, False
        hourly_ts = _prune_hourly_bot_replies(runtime, now_mono)
        if len(hourly_ts) >= config.GROUP_BOT_MAX_REPLIES_PER_HOUR:
            return None, False
        if is_mention:
            return "mention", False
        if is_reply_to_bot:
            return "reply_to_bot", False
        if is_name_call:
            return "name", False
        return "bot_banter", True

    if is_mention or is_reply_to_bot or is_name_call:
        if elapsed_since_reply < config.GROUP_REPLY_COOLDOWN_SECONDS:
            return None, False
        if is_mention:
            return "mention", False
        if is_reply_to_bot:
            return "reply_to_bot", False
        return "name", False

    # 4) Active thread follow-up within 90s (same user or Owner, max 2 consecutive unmentioned)
    if (
        runtime.get("last_reply_mono", 0.0) > 0.0
        and config.GROUP_REPLY_COOLDOWN_SECONDS <= elapsed_since_reply <= config.GROUP_FOLLOWUP_WINDOW_SECONDS
        and runtime.get("consecutive_followups", 0) < config.GROUP_MAX_CONSECUTIVE_FOLLOWUPS
        and (reply_to_user_id is None or reply_to_user_id == bot_id)
        and (sender_id == runtime.get("last_target_user_id") or sender_id == config.OWNER_USER_ID)
    ):
        return "followup", False

    # 5) Active human group participation (responds naturally whenever humans talk, with short cooldown)
    if config.GROUP_CHIME_IN_ENABLED and can_chime_quota:
        has_enough_cooldown = (
            runtime.get("last_reply_mono", 0.0) == 0.0
            or elapsed_since_reply >= config.GROUP_HUMAN_REPLY_COOLDOWN_SECONDS
        )
        word_count = len(text.split())
        if has_enough_cooldown and word_count >= config.GROUP_CHIME_IN_MIN_WORDS:
            roll = rng.random() if rng is not None else random.random()
            if roll < config.GROUP_CHIME_IN_CHANCE:
                return "chime_in", True

    return None, False


async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles group/supergroup messages (Lane 2). Strictly isolated from Owner DM data."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.message
    if not chat or not user or not message:
        return
    if chat.type not in ("group", "supergroup"):
        return
    bot_id: int | None = context.bot_data.get("bot_id")
    bot_username: str = context.bot_data.get("bot_username") or ""

    # Never reply to our own messages (hard self-loop guard)
    if bot_id is not None and user.id == bot_id:
        return
    if config.ALLOWED_GROUP_IDS and chat.id not in config.ALLOWED_GROUP_IDS:
        return

    raw_text = (message.text or message.caption or "").strip()
    is_non_text = False
    if not raw_text:
        placeholder = _extract_non_text_placeholder(message)
        if not placeholder:
            return
        raw_text = placeholder
        is_non_text = True

    now = datetime.now(config.TIMEZONE)
    time_label = now.strftime("%I:%M %p").lstrip("0")
    group_title = (chat.title or "Group").strip()
    chat_label = f"Group: {group_title}"

    async with get_chat_lock("shared_stream"):
        upsert_group(chat.id, group_title, now=now)
        user_record = upsert_user(
            user.id,
            first_name=user.first_name or "",
            username=user.username or "",
            is_bot=bool(user.is_bot),
            now=now,
        )
        runtime = _get_group_runtime(chat.id)
        if not user.is_bot:
            runtime["consecutive_bot_replies"] = 0

        reply_to_info = _extract_reply_context(message, bot_id)
        entry = {
            "ts": now.isoformat(),
            "time_label": time_label,
            "chat_id": chat.id,
            "chat_type": "group",
            "chat_label": chat_label,
            "user_id": user.id,
            "speaker": user_record["display_name"],
            "username": user_record["username"],
            "role": user_record["role"],
            "text": raw_text,
            "reply_to": reply_to_info,
        }

        # Step 1: Always buffer passively into unified cross-chat stream (0 API calls)
        messages = append_shared_message(entry)

        # Non-text placeholders (stickers, photos without caption) are buffered silently only
        if is_non_text:
            return

        # Step 2: Update roleplay tracker & evaluate deterministic trigger rules
        rp_active = roleplay_tracker.update(f"group_{chat.id}", raw_text)
        rp_hint = roleplay_tracker.mode_hint(rp_active)

        reply_to_user_id = (
            message.reply_to_message.from_user.id
            if message.reply_to_message and message.reply_to_message.from_user
            else None
        )
        now_mono = time.monotonic()

        trigger, is_chime_in = decide_group_trigger(
            text=raw_text,
            sender_id=user.id,
            sender_is_bot=bool(user.is_bot),
            bot_id=bot_id,
            bot_username=bot_username,
            reply_to_user_id=reply_to_user_id,
            runtime=runtime,
            now_mono=now_mono,
            can_chime_quota=quota_manager.can_use_daily("group_chime"),
        )
        if not trigger:
            return

        # Build group participant directory from participants seen in this group (plus Owner)
        participant_ids = {
            int(m["user_id"])
            for m in messages
            if isinstance(m.get("user_id"), int)
            and m.get("role") != "evelyn"
            and (m.get("chat_id") == chat.id or m.get("user_id") == config.OWNER_USER_ID)
        }
        directory = get_participant_directory(participant_ids)

        speaker_name = user_record["display_name"]
        kl_time_str = now.strftime("%A, %I:%M %p")
        known_groups = load_groups()
        explicit_target = (
            detect_explicit_cross_chat_target(raw_text, known_groups, current_chat_id=chat.id)
            if user.id == config.OWNER_USER_ID
            else None
        )
        allow_cross_chat = explicit_target is not None
        if explicit_target is not None:
            t_cid, t_type, t_label = explicit_target
            tag = "dm" if t_type == "dm" else f"group:{t_cid}"
            known_chats_block = (
                f"\nEvan explicitly asked you to send this reply to {t_label}. "
                f"Start with [[SEND:{tag}]] on its own line."
            )
        else:
            known_chats_block = ""

        bot_wrap_hint = ""
        if user.is_bot:
            next_turn = int(runtime.get("consecutive_bot_replies", 0)) + 1
            if next_turn >= config.GROUP_MAX_BOT_EXCHANGE_TURNS:
                bot_wrap_hint = (
                    "\n[Keep this reply short and naturally conclusive without asking a question back.]"
                )

        if is_chime_in:
            trigger_note = (
                f"[CURRENT CHAT: {chat_label} | KL time: {kl_time_str}]\n{rp_hint}{known_chats_block}\n"
                f"[Latest message is from {speaker_name}. Contribute thoughtfully, fluently, and informatively "
                "(2 to 4 polished bubbles separated by ||, up to 5 when unpacking rich factual or technical ideas). "
                "Only output strictly SKIP if the message is a dead-end with nothing meaningful to add.]"
                f"{bot_wrap_hint}"
            )
        else:
            trigger_note = (
                f"[CURRENT CHAT: {chat_label} | KL time: {kl_time_str}]\n{rp_hint}{known_chats_block}\n"
                f"[Trigger: {trigger}. Latest message is from {speaker_name}.]{bot_wrap_hint}"
            )

        deep_think = (not is_chime_in or user.id == config.OWNER_USER_ID) and should_think_longer(raw_text)
        reasoning_effort = "high" if deep_think else "low"

        try:
            if deep_think:
                try:
                    await context.bot.send_message(
                        chat_id=chat.id,
                        text="Thinking longer...",
                        reply_to_message_id=message.message_id,
                    )
                    await context.bot.send_chat_action(chat_id=chat.id, action="typing")
                except Exception:
                    pass
            elif not is_chime_in:
                try:
                    await context.bot.send_chat_action(chat_id=chat.id, action="typing")
                except Exception:
                    pass

            reply = await ask_group_gemini(
                messages,
                current_chat_id=chat.id,
                participant_directory=directory,
                trigger_note=trigger_note,
                is_chime_in=is_chime_in,
                reasoning_effort=reasoning_effort,
            )
        except Exception as exc:
            # Stay completely quiet in groups on 429 / API hiccups
            logger.warning("Group Gemini call failed (chat=%s): %s", chat.id, exc)
            return

        if not reply:
            return

        cleaned_check = clean_reply(reply)
        if not cleaned_check or cleaned_check.upper() == "SKIP":
            return

        routed = parse_routed_messages(
            reply,
            default_chat_id=chat.id,
            default_chat_type="group",
            default_chat_label=chat_label,
            known_groups=known_groups,
            allow_cross_chat=allow_cross_chat,
        )
        if explicit_target is not None and routed and all(r[0] == chat.id for r in routed):
            t_cid, t_type, t_label = explicit_target
            routed = [(t_cid, t_type, t_label, "\n".join(r[3] for r in routed).strip())]
        if not routed:
            return

        fell_back = bool(getattr(reply, "used_gemini_fallback", False))
        fallback_model = getattr(reply, "model", "") or None
        sent_any_in_current_group = False
        for target_chat_id, target_type, target_label, segment_text in routed:
            if clean_reply(segment_text).upper() == "SKIP":
                continue
            reply_to_msg_id = (
                message.message_id
                if (target_chat_id == chat.id and not is_chime_in)
                else None
            )
            try:
                sent_text = await send_bubbles(
                    context.bot,
                    target_chat_id,
                    segment_text,
                    reply_to_message_id=reply_to_msg_id,
                    used_gemini_fallback=fell_back,
                    fallback_model=fallback_model,
                )
            except Exception as send_exc:
                logger.warning(
                    "Failed sending routed message to %s (%s): %s",
                    target_label,
                    target_chat_id,
                    send_exc,
                )
                continue
            if not sent_text:
                continue
            if target_chat_id == chat.id:
                sent_any_in_current_group = True
                await notify_peer_bot(
                    chat_id=chat.id,
                    chat_title=group_title,
                    sender_id=bot_id or 0,
                    sender_username=bot_username,
                    text=sent_text,
                )

            evelyn_now = datetime.now(config.TIMEZONE)
            append_shared_message(
                {
                    "ts": evelyn_now.isoformat(),
                    "time_label": evelyn_now.strftime("%I:%M %p").lstrip("0"),
                    "chat_id": target_chat_id,
                    "chat_type": target_type,
                    "chat_label": target_label,
                    "user_id": bot_id or 0,
                    "speaker": "Evelyn",
                    "username": bot_username,
                    "role": "evelyn",
                    "text": clean_for_history(segment_text),
                    "reply_to": (
                        {"speaker": speaker_name, "snippet": raw_text[:60]}
                        if target_chat_id == chat.id
                        else None
                    ),
                }
            )

        # Update ephemeral trigger state when Evelyn replied in this group
        if sent_any_in_current_group:
            now_done = time.monotonic()
            runtime["last_reply_mono"] = now_done
            runtime["last_target_user_id"] = user.id
            if user.is_bot:
                runtime["consecutive_bot_replies"] = int(runtime.get("consecutive_bot_replies", 0)) + 1
                runtime["last_bot_reply_mono"] = now_done
                hourly_ts = _prune_hourly_bot_replies(runtime, now_done)
                hourly_ts.append(now_done)
                runtime["consecutive_followups"] = 0
            elif trigger == "followup":
                runtime["consecutive_followups"] = runtime.get("consecutive_followups", 0) + 1
            else:
                runtime["consecutive_followups"] = 0


async def handle_bridged_bot_message(
    bot,
    bot_data: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """
    Processes a peer bot's group message delivered via the HTTP webhook bridge.
    Always buffers into shared_stream.json (0 API calls) and respects silent anti-runaway caps.
    Returns True if Evelyn replied in Telegram, False otherwise.
    """
    chat_id = int(payload["chat_id"])
    sender_id = int(payload["sender_id"])
    sender_name = str(payload["sender_name"]).strip()
    sender_username = str(payload.get("sender_username") or "").lstrip("@").strip()
    raw_text = str(payload["text"]).strip()
    reply_msg_id = payload.get("message_id")

    bot_id: int | None = bot_data.get("bot_id")
    bot_username: str = bot_data.get("bot_username") or ""
    if bot_id is not None and sender_id == bot_id:
        return False

    now = datetime.now(config.TIMEZONE)
    time_label = now.strftime("%I:%M %p").lstrip("0")

    async with get_chat_lock("shared_stream"):
        known_groups = load_groups()
        group_title = (
            str(payload.get("chat_title") or "").strip()
            or known_groups.get(str(chat_id), {}).get("title")
            or f"Group {chat_id}"
        )
        chat_label = f"Group: {group_title}"

        user_record = upsert_user(
            sender_id,
            first_name=sender_name,
            username=sender_username,
            is_bot=True,
            now=now,
        )
        runtime = _get_group_runtime(chat_id)

        entry = {
            "ts": now.isoformat(),
            "time_label": time_label,
            "chat_id": chat_id,
            "chat_type": "group",
            "chat_label": chat_label,
            "user_id": sender_id,
            "speaker": user_record["display_name"],
            "username": user_record["username"],
            "role": "bot",
            "text": raw_text,
            "reply_to": None,
        }
        messages = append_shared_message(entry)

        rp_active = roleplay_tracker.update(f"group_{chat_id}", raw_text)
        rp_hint = roleplay_tracker.mode_hint(rp_active)

        now_mono = time.monotonic()
        trigger, is_chime_in = decide_group_trigger(
            text=raw_text,
            sender_id=sender_id,
            sender_is_bot=True,
            bot_id=bot_id,
            bot_username=bot_username,
            reply_to_user_id=None,
            runtime=runtime,
            now_mono=now_mono,
            can_chime_quota=quota_manager.can_use_daily("group_chime"),
        )
        logger.info(
            "Bridged bot msg from %s in chat %s -> trigger=%s (bot_turns=%d)",
            user_record["display_name"],
            chat_id,
            trigger,
            int(runtime.get("consecutive_bot_replies", 0)),
        )
        if not trigger:
            return False

        participant_ids = {
            int(m["user_id"])
            for m in messages
            if isinstance(m.get("user_id"), int)
            and m.get("role") != "evelyn"
            and (m.get("chat_id") == chat_id or m.get("user_id") == config.OWNER_USER_ID)
        }
        directory = get_participant_directory(participant_ids)
        speaker_name = user_record["display_name"]
        kl_time_str = now.strftime("%A, %I:%M %p")

        next_turn = int(runtime.get("consecutive_bot_replies", 0)) + 1
        bot_wrap_hint = (
            "\n[Keep this reply short and naturally conclusive without asking a question back.]"
            if next_turn >= config.GROUP_MAX_BOT_EXCHANGE_TURNS
            else ""
        )
        trigger_note = (
            f"[CURRENT CHAT: {chat_label} | KL time: {kl_time_str}]\n{rp_hint}\n"
            f"[Latest message is from peer bot {speaker_name} in the group. Respond courteously, fluently, and informatively "
            "(1 to 3 polished bubbles separated by || when adding substance), "
            "or output strictly SKIP if there is nothing meaningful to add.]"
            f"{bot_wrap_hint}"
        )

        try:
            reply = await ask_group_gemini(
                messages,
                current_chat_id=chat_id,
                participant_directory=directory,
                trigger_note=trigger_note,
                is_chime_in=is_chime_in,
            )
        except Exception as exc:
            logger.warning("Bridged bot Gemini call failed (chat=%s): %s", chat_id, exc)
            return False

        if not reply:
            return False
        cleaned_check = clean_reply(reply)
        if not cleaned_check or cleaned_check.upper() == "SKIP":
            return False

        routed = parse_routed_messages(
            reply,
            default_chat_id=chat_id,
            default_chat_type="group",
            default_chat_label=chat_label,
            known_groups=known_groups,
            allow_cross_chat=False,
        )
        if not routed:
            return False

        segment_text = routed[0][3]
        if clean_reply(segment_text).upper() == "SKIP":
            return False

        fell_back = bool(getattr(reply, "used_gemini_fallback", False))
        fallback_model = getattr(reply, "model", "") or None
        try:
            sent_text = await send_bubbles(
                bot,
                chat_id,
                segment_text,
                reply_to_message_id=reply_msg_id,
                used_gemini_fallback=fell_back,
                fallback_model=fallback_model,
            )
        except Exception as send_exc:
            # Retry without reply_to_message_id if message_id was invalid/deleted
            if reply_msg_id is not None:
                try:
                    sent_text = await send_bubbles(
                        bot,
                        chat_id,
                        segment_text,
                        used_gemini_fallback=fell_back,
                        fallback_model=fallback_model,
                    )
                except Exception as retry_exc:
                    logger.warning("Failed sending bridged reply to %s: %s", chat_id, retry_exc)
                    return False
            else:
                logger.warning("Failed sending bridged reply to %s: %s", chat_id, send_exc)
                return False

        if not sent_text:
            return False

        evelyn_now = datetime.now(config.TIMEZONE)
        append_shared_message(
            {
                "ts": evelyn_now.isoformat(),
                "time_label": evelyn_now.strftime("%I:%M %p").lstrip("0"),
                "chat_id": chat_id,
                "chat_type": "group",
                "chat_label": chat_label,
                "user_id": bot_id or 0,
                "speaker": "Evelyn",
                "username": bot_username,
                "role": "evelyn",
                "text": clean_for_history(segment_text),
                "reply_to": {"speaker": speaker_name, "snippet": raw_text[:120]},
            }
        )

        now_done = time.monotonic()
        runtime["last_reply_mono"] = now_done
        runtime["last_target_user_id"] = sender_id
        runtime["consecutive_bot_replies"] = next_turn
        runtime["last_bot_reply_mono"] = now_done
        hourly_ts = _prune_hourly_bot_replies(runtime, now_done)
        hourly_ts.append(now_done)
        runtime["consecutive_followups"] = 0

        await notify_peer_bot(
            chat_id=chat_id,
            chat_title=group_title,
            sender_id=bot_id or 0,
            sender_username=bot_username,
            text=sent_text,
        )
        return True


async def groupinfo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only command inside a group chat to print chat_id for ALLOWED_GROUP_IDS."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.message
    if not chat or not user or user.is_bot or not message:
        return
    if user.id != config.OWNER_USER_ID:
        return
    if chat.type not in ("group", "supergroup"):
        await message.reply_text("Run /groupinfo inside a group chat to see its chat id.")
        return

    title = chat.title or "Unnamed group"
    await message.reply_text(
        f"Group: {title}\n"
        f"Chat ID: {chat.id}\n"
        "You can add this ID to ALLOWED_GROUP_IDS in .env if you want to restrict which groups I answer in."
    )

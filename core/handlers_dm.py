"""Owner Private DM handlers and Owner-only commands (with strict lane guards)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import re
import time

from telegram import Update
from telegram.ext import ContextTypes

from core import config
from core.bridge import get_peer_bridge_config, notify_peer_bot, set_peer_bridge_override
from core.llm import (
    QuotaExceededError,
    ask_dm_gemini,
    clean_for_history,
    detect_explicit_cross_chat_target,
    extract_chat_updates,
    is_cross_chat_followup_send,
    parse_routed_messages,
    send_bubbles,
    should_think_longer,
)
from core.quota import quota_manager
from core.roleplay import roleplay_tracker
from core.storage import (
    add_daily_tasks,
    append_shared_message,
    complete_daily_tasks,
    format_known_chats_block,
    get_chat_lock,
    load_daily_tasks,
    load_groups,
    load_reminders,
    load_state,
    load_users,
    save_daily_tasks,
    save_dm_history,
    save_reminders,
    save_shared_messages,
    save_state,
    set_user_alias,
    upsert_user,
)
from core.supabase_client import (
    build_context_snapshot,
    fetch_autumn_data,
    fetch_today_calendar,
    format_event_line,
    is_supabase_configured,
)

logger = logging.getLogger("evelyn.dm")

# Remembers the last explicitly requested cross-chat target for 3 minutes so short
# follow-ups like "send it again" route to that same group cleanly.
_LAST_DM_TARGET: dict[str, object] = {"target": None, "mono": 0.0}
_LAST_DM_TARGET_TTL_SECONDS = 180.0


def is_owner_private_dm(update: Update) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or user.is_bot:
        return False
    return chat.type == "private" and user.id == config.OWNER_USER_ID


def is_group_chat(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type in ("group", "supergroup"))


async def _reject_if_not_owner_dm(update: Update) -> bool:
    """
    Returns True if the update is NOT an Owner Private DM (and handles group refusal).
    Hard privacy firewall for Owner-only commands.
    """
    if is_owner_private_dm(update):
        return False
    if is_group_chat(update) and update.message and update.effective_user and not update.effective_user.is_bot:
        await update.message.reply_text("that one only works in private chat")
    return True


async def handle_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles private DM text messages (Lane 1: Owner DM, Lane 3: Unauthorized DM)."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.message
    if not chat or not user or user.is_bot or chat.type != "private":
        return
    if not message or not message.text:
        return

    # Lane 3: Unauthorized private DM -> ignore silently when ALLOW_OTHER_DMS is False
    if user.id != config.OWNER_USER_ID:
        if not config.ALLOW_OTHER_DMS:
            logger.info("Ignoring unauthorized private DM from user_id=%s", user.id)
            return
        return

    now = datetime.now(config.TIMEZONE)
    time_label = now.strftime("%A, %I:%M %p").replace(" 0", " ")
    raw_text = message.text
    bot_id: int | None = context.bot_data.get("bot_id")
    bot_username: str = context.bot_data.get("bot_username") or ""

    async with get_chat_lock("shared_stream"):
        user_record = upsert_user(
            user.id,
            first_name=user.first_name or "Evan",
            username=user.username or "",
            now=now,
        )

        # Record interaction timestamp for spontaneous check-in cooldown
        state = load_state()
        state["last_user_msg_iso"] = now.isoformat()
        save_state(state)

        try:
            await context.bot.send_chat_action(chat_id=chat.id, action="typing")
        except Exception:
            pass

        # Extract any reminders/daily tasks and fetch live Autumn data concurrently
        _, data = await asyncio.gather(
            extract_chat_updates(raw_text, now),
            fetch_autumn_data(now),
        )

        # Append Evan's DM message to the unified cross-chat stream
        shared_messages = append_shared_message(
            {
                "ts": now.isoformat(),
                "time_label": time_label,
                "chat_id": chat.id,
                "chat_type": "dm",
                "chat_label": "DM",
                "user_id": user.id,
                "speaker": user_record["display_name"] or "Evan",
                "username": user_record["username"],
                "role": "owner",
                "text": raw_text,
                "reply_to": None,
            }
        )

        # Build snapshot + deterministic cross-chat target detection
        snapshot = build_context_snapshot(data)
        rp_active = roleplay_tracker.update(f"dm_{chat.id}", raw_text)
        rp_hint = roleplay_tracker.mode_hint(rp_active)
        known_groups = load_groups()
        now_mono = time.monotonic()
        explicit_target = detect_explicit_cross_chat_target(
            raw_text, known_groups, current_chat_id=chat.id
        )
        if explicit_target is not None:
            _LAST_DM_TARGET["target"] = explicit_target
            _LAST_DM_TARGET["mono"] = now_mono
        elif (
            is_cross_chat_followup_send(raw_text)
            and _LAST_DM_TARGET["target"] is not None
            and (now_mono - float(_LAST_DM_TARGET["mono"])) <= _LAST_DM_TARGET_TTL_SECONDS
        ):
            explicit_target = _LAST_DM_TARGET["target"]  # type: ignore[assignment]
            _LAST_DM_TARGET["mono"] = now_mono

        allow_cross_chat = explicit_target is not None

        if explicit_target is not None:
            t_cid, t_type, t_label = explicit_target
            routing_ctx = (
                f"\nEvan explicitly asked you to send a message to {t_label} (id: {t_cid}). "
                f"Write the message directly for {t_label} starting with [[SEND:group:{t_cid}]] on its own line, "
                "and optionally add [[SEND:dm]] followed by a short confirmation back to Evan."
            )
        else:
            routing_ctx = ""

        deep_think = should_think_longer(raw_text)
        reasoning_effort = "high" if deep_think else "low"

        if deep_think:
            try:
                await context.bot.send_message(chat_id=chat.id, text="Thinking longer...")
                await context.bot.send_chat_action(chat_id=chat.id, action="typing")
            except Exception:
                pass

        try:
            reply = await ask_dm_gemini(
                messages=shared_messages,
                current_chat_id=chat.id,
                background_context=f"{rp_hint}{routing_ctx}\n{snapshot}",
                reasoning_effort=reasoning_effort,
            )
            fell_back = bool(getattr(reply, "used_gemini_fallback", False))
            fallback_model = getattr(reply, "model", "") or None
            routed = parse_routed_messages(
                reply,
                default_chat_id=chat.id,
                default_chat_type="dm",
                default_chat_label="DM",
                known_groups=known_groups,
                allow_cross_chat=allow_cross_chat,
            )
            # Fallback: if Evan explicitly named a target group and the model forgot the [[SEND:...]] tag,
            # automatically deliver Evelyn's reply to that target group and send a quick DM confirmation.
            auto_confirm_dm = False
            if explicit_target is not None and routed and all(r[0] == chat.id for r in routed):
                t_cid, t_type, t_label = explicit_target
                combined_body = "\n".join(r[3] for r in routed).strip()
                routed = [
                    (t_cid, t_type, t_label, combined_body),
                    (chat.id, "dm", "DM", f"I have delivered your message to {t_label.removeprefix('Group: ')}."),
                ]
                auto_confirm_dm = True
            for seg_idx, (target_chat_id, target_type, target_label, segment_text) in enumerate(routed):
                show_fallback = fell_back and not (auto_confirm_dm and seg_idx == len(routed) - 1)
                try:
                    sent_text = await send_bubbles(
                        context.bot,
                        target_chat_id,
                        segment_text,
                        used_gemini_fallback=show_fallback,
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
                if sent_text:
                    evelyn_now = datetime.now(config.TIMEZONE)
                    append_shared_message(
                        {
                            "ts": evelyn_now.isoformat(),
                            "time_label": evelyn_now.strftime("%A, %I:%M %p").replace(" 0", " "),
                            "chat_id": target_chat_id,
                            "chat_type": target_type,
                            "chat_label": target_label,
                            "user_id": bot_id or 0,
                            "speaker": "Evelyn",
                            "username": bot_username,
                            "role": "evelyn",
                            "text": clean_for_history(segment_text),
                            "reply_to": None,
                        }
                    )
                    if target_type == "group":
                        await notify_peer_bot(
                            chat_id=target_chat_id,
                            chat_title=target_label.removeprefix("Group: "),
                            sender_id=bot_id or 0,
                            sender_username=bot_username,
                            text=sent_text,
                        )
        except QuotaExceededError:
            await message.reply_text(
                "We have reached today's daily API quota. It resets at midnight Pacific time."
            )
        except Exception as exc:
            logger.error("Error replying to Owner DM: %s", exc)
            err_str = str(exc)
            if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                await message.reply_text(
                    "Please allow a brief moment, we just reached the per-minute request limit."
                )
            else:
                await message.reply_text(
                    "Something interrupted that response briefly. Please send your message again in a moment."
                )


# ==============================================================================
# COMMANDS (SHARED /help ROUTER + OWNER-ONLY DM COMMANDS)
# ==============================================================================
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shows full command list in Owner DM, or group-safe instructions in groups."""
    chat = update.effective_chat
    user = update.effective_user
    message = update.message
    if not chat or not user or user.is_bot or not message:
        return

    if is_owner_private_dm(update):
        help_text = (
            "Here is everything you can use with me here:\n\n"
            "/help - Show this full list of commands\n"
            "/status - See your live Autumn study hours, steps, today's calendar, and daily tasks\n"
            "/schedule - List all your classes and calendar events for today\n"
            "/tasks - View the daily tasks you set for today\n"
            "/add <task> - Add one or more daily tasks (use commas or new lines for multiple)\n"
            "/done <number or name> - Check off a daily task (example: /done 1)\n"
            "/cleartasks - Clear all of today's daily tasks\n"
            "/reminders - View your active custom check-in times\n"
            "/clear - Clear all custom check-in times\n"
            "/alias <@user or id> <name> [| note] - Save a nickname or quick note for someone from a group\n"
            "/groups - List known group chats Evelyn can message\n"
            "/bridge [url] [secret] - View or update the peer bot bridge tunnel URL\n"
            "/quota - Check today's Gemini API usage and remaining quota\n"
            "/reset - Reset shared conversation memory for a fresh start\n"
            "/groupinfo - Run inside a group chat to see its chat id\n\n"
            "Or just text me normally about anything at all."
        )
        await message.reply_text(help_text)
        return

    if is_group_chat(update):
        if config.ALLOWED_GROUP_IDS and chat.id not in config.ALLOWED_GROUP_IDS:
            return
        bot_username = context.bot_data.get("bot_username") or ""
        mention_hint = f"@{bot_username}" if bot_username else "tagging me"
        group_help = (
            f"just tag {mention_hint}, reply to one of my messages, or say Evelyn / Evie if you want me to jump in. "
            "i might also chime in on my own once in a while if something catches my eye"
        )
        await message.reply_text(group_help)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    now = datetime.now(config.TIMEZONE)
    data = await fetch_autumn_data(now)
    snapshot = build_context_snapshot(data)
    await update.message.reply_text(snapshot)


async def schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    now = datetime.now(config.TIMEZONE)
    today_str = now.strftime("%Y-%m-%d")
    if not is_supabase_configured():
        await update.message.reply_text("Supabase is not configured yet.")
        return

    cal_rows = await fetch_today_calendar(now)
    if cal_rows is None:
        await update.message.reply_text("Could not read calendar_events_cache right now.")
        return
    if not cal_rows:
        await update.message.reply_text("No classes or calendar events listed for today.")
        return

    lines = [f"Today's Calendar ({today_str}):"] + [
        f"{i}. {format_event_line(ev, today_str)}" for i, ev in enumerate(cal_rows, 1)
    ]
    await update.message.reply_text("\n".join(lines))


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    today_str = datetime.now(config.TIMEZONE).strftime("%Y-%m-%d")
    tasks = load_daily_tasks(today_str)
    if not tasks:
        await update.message.reply_text(
            "No daily tasks set for today yet. Tell me in chat what you want to do today, or use /add your task."
        )
        return

    lines = [f"Today's Daily Tasks ({today_str}):"]
    for i, t in enumerate(tasks, 1):
        box = "[x]" if t.get("done") else "[ ]"
        lines.append(f"{i}. {box} {t.get('text', 'Untitled')}")
    await update.message.reply_text("\n".join(lines))


async def add_task_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    raw = (update.message.text or "").partition(" ")[2].strip()
    if not raw:
        await update.message.reply_text(
            "Tell me what to add. Example: /add review circuits notes, go for a 5k run"
        )
        return

    today_str = datetime.now(config.TIMEZONE).strftime("%Y-%m-%d")
    items = [part.strip() for part in re.split(r"[\n,]+", raw) if part.strip()]
    added = add_daily_tasks(today_str, items)
    if not added:
        await update.message.reply_text("Those are already on your list for today.")
        return
    await update.message.reply_text("Added to today's list: " + ", ".join(added))


async def done_task_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    arg = (update.message.text or "").partition(" ")[2].strip()
    today_str = datetime.now(config.TIMEZONE).strftime("%Y-%m-%d")
    tasks = load_daily_tasks(today_str)
    if not tasks:
        await update.message.reply_text("You do not have any daily tasks saved for today yet.")
        return
    if not arg:
        await update.message.reply_text("Send the task number or name. Example: /done 1")
        return

    if arg.isdigit():
        idx = int(arg) - 1
        if 0 <= idx < len(tasks):
            tasks[idx]["done"] = True
            save_daily_tasks(today_str, tasks)
            await update.message.reply_text(f"Marked complete: {tasks[idx]['text']}. Well done, Evan.")
            return
        await update.message.reply_text("That task number is not on today's list.")
        return

    completed = complete_daily_tasks(today_str, [arg])
    if completed:
        await update.message.reply_text("Marked complete: " + ", ".join(completed) + ". Well done, Evan.")
    else:
        await update.message.reply_text("Could not find a matching open task on today's list.")


async def clear_tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    today_str = datetime.now(config.TIMEZONE).strftime("%Y-%m-%d")
    save_daily_tasks(today_str, [])
    await update.message.reply_text("Cleared today's daily tasks.")


async def list_reminders_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    reminders = load_reminders()
    if not reminders:
        await update.message.reply_text(
            "No custom check-in times saved right now. Just tell me a time anytime "
            "(plus I still do 8:00 AM, 10:00 PM, and occasional spontaneous check-ins)."
        )
        return

    lines = ["Active Requested Check-Ins:"]
    for i, r in enumerate(reminders, 1):
        tag = "Daily" if r.get("recurring") else "One-time"
        lines.append(f"{i}. {r['time']} ({tag}) - {r.get('reason', 'Check-in')}")
    await update.message.reply_text("\n".join(lines))


async def clear_reminders_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _reject_if_not_owner_dm(update):
        return
    save_reminders([])
    await update.message.reply_text("Cleared all custom check-in times.")


async def alias_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner DM command: /alias <user_id_or_username> <nickname> [| note]"""
    if await _reject_if_not_owner_dm(update):
        return
    raw = (update.message.text or "").partition(" ")[2].strip()
    if not raw:
        users = load_users()
        if not users:
            await update.message.reply_text(
                "No users saved yet. Once people chat in a group with me, use:\n"
                "/alias <@username or id> <nickname> [| short note]"
            )
            return
        lines = ["Known People:"]
        for uid, info in sorted(users.items()):
            dname = info.get("display_name") or info.get("first_name") or uid
            uname = f"@{info['username']}" if info.get("username") else "no username"
            note = f" | {info['note']}" if info.get("note") else ""
            lines.append(f"- {dname} ({uname}, id: {uid}, {info.get('role', 'member')}){note}")
        lines.append("\nUsage: /alias <@username or id> <nickname> [| short note]")
        await update.message.reply_text("\n".join(lines))
        return

    parts = raw.split(None, 1)
    if len(parts) < 2:
        await update.message.reply_text(
            "Usage: /alias <@username or id> <nickname> [| short note]\n"
            "Example: /alias @jason_lim Jay | roommate from UM"
        )
        return

    identifier, rest = parts[0], parts[1].strip()
    if "|" in rest:
        nick_part, note_part = rest.split("|", 1)
        nickname = nick_part.strip()
        note = note_part.strip()
    else:
        nickname = rest
        note = ""

    result = set_user_alias(identifier, nickname, note)
    if result is None:
        await update.message.reply_text(
            f"Could not find {identifier} in known users yet. Use their numeric Telegram user ID or wait until they send a message in a group."
        )
        return

    uid, record = result
    summary = f"Saved {record['display_name']} (id {uid})"
    if record.get("note"):
        summary += f" with note: {record['note']}"
    await update.message.reply_text(summary)


async def quota_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner DM command: shows today's Gemini API usage with zero API calls."""
    if await _reject_if_not_owner_dm(update):
        return
    st = quota_manager.get_status()
    text = (
        f"API Quota Status ({st['date_pt']} PT, model: {config.ACTIVE_MODEL})\n"
        f"Total used: {st['total_used']} / {st['daily_limit']} RPD ({st['remaining_total']} remaining)\n"
        f"Owner DM: {st['dm_used']} calls\n"
        f"Groups: {st['group_used']} calls (group cap {st['group_daily_cap']}, {st['group_remaining']} left before Owner reserve)\n"
        f"Owner DM reserve: {st['owner_reserve']} calls protected\n"
        f"Current RPM window: {st['rpm_current']} / {st['rpm_soft_cap']} soft cap"
    )
    await update.message.reply_text(text)


async def groups_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner DM command: lists known group chats Evelyn has seen and can message."""
    if await _reject_if_not_owner_dm(update):
        return
    groups = load_groups()
    if not groups:
        await update.message.reply_text(
            "No group chats recorded yet. Once someone sends a message in a group where I am added, it will show up here automatically."
        )
        return
    lines = ["Known Group Chats:"]
    for gid, info in sorted(groups.items(), key=lambda kv: kv[1].get("title", "").lower()):
        lines.append(f"- {info.get('title', 'Unnamed')} (id: {info.get('chat_id', gid)})")
    lines.append("\nYou can ask me in DM to send a message to any of these groups by name.")
    await update.message.reply_text("\n".join(lines))


async def bridge_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner DM command: /bridge [new_url] [new_secret] to update peer tunnel live."""
    if await _reject_if_not_owner_dm(update):
        return
    raw = (update.message.text or "").partition(" ")[2].strip()
    if not raw:
        cfg = get_peer_bridge_config()
        await update.message.reply_text(
            "Peer Bot Bridge Status:\n"
            f"Outbox URL: {cfg.get('outbox_url') or '(not set)'}\n"
            f"Webhook URL: {cfg.get('webhook_url') or '(not set)'}\n"
            f"Group Chat ID: {cfg.get('chat_id') or '(any known group)'}\n\n"
            "To update when Wen Feng restarts his tunnel:\n"
            "/bridge https://new-tunnel.trycloudflare.com"
        )
        return

    parts = raw.split()
    new_url = parts[0]
    new_secret = parts[1] if len(parts) >= 2 else None
    if not (new_url.startswith("http://") or new_url.startswith("https://")):
        await update.message.reply_text("Please send a valid http:// or https:// URL.")
        return

    updated = set_peer_bridge_override(new_url, secret=new_secret)
    await update.message.reply_text(
        f"Updated peer bridge live!\nOutbox: {updated['outbox_url']}\nMessage: {updated['webhook_url']}"
    )


async def reset_dm_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner DM command: clears shared conversation history for a fresh start."""
    if await _reject_if_not_owner_dm(update):
        return
    async with get_chat_lock("shared_stream"):
        save_shared_messages([])
        save_dm_history([])
        roleplay_tracker.reset()
    await send_bubbles(
        context.bot,
        update.effective_chat.id,
        "Conversation history has been cleared. || Good to start fresh with you, Evan. What topic or question would you like to explore today?",
    )

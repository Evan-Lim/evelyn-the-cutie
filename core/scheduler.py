"""Owner DM-only scheduled jobs (08:00 / 22:00 anchors, custom reminders, spontaneous check-ins)."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import random

from telegram.ext import ContextTypes

from core import config
from core.llm import (
    QuotaExceededError,
    ask_dm_gemini,
    clean_for_history,
    clean_reply,
    send_bubbles,
)
from core.roleplay import roleplay_tracker
from core.storage import (
    append_shared_message,
    get_chat_lock,
    load_reminders,
    load_shared_messages,
    load_state,
    save_reminders,
    save_state,
)
from core.supabase_client import (
    build_context_snapshot,
    fetch_autumn_data,
    is_event_active_now,
)

logger = logging.getLogger("evelyn.scheduler")


def _record_evelyn_dm(reply_raw: str, now: datetime) -> None:
    append_shared_message(
        {
            "ts": now.isoformat(),
            "time_label": now.strftime("%A, %I:%M %p").replace(" 0", " "),
            "chat_id": config.OWNER_USER_ID,
            "chat_type": "dm",
            "chat_label": "DM",
            "user_id": 0,
            "speaker": "Evelyn",
            "username": "",
            "role": "evelyn",
            "text": clean_for_history(reply_raw),
            "reply_to": None,
        }
    )


async def exact_schedule_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every 60 seconds for Owner DM 08:00 / 22:00 anchors + user-requested times."""
    now = datetime.now(config.TIMEZONE)
    current_hhmm = now.strftime("%H:%M")
    today_str = now.strftime("%Y-%m-%d")
    time_label = now.strftime("%A, %I:%M %p")
    snapshot = None

    async with get_chat_lock("shared_stream"):
        # A. Built-in Morning (08:00) & Evening (22:00) anchors (once per day each)
        if current_hhmm in ("08:00", "22:00"):
            state = load_state()
            anchor_dates = state.setdefault("last_anchor_dates", {})
            if anchor_dates.get(current_hhmm) != today_str:
                anchor_dates[current_hhmm] = today_str
                save_state(state)

                data = await fetch_autumn_data(now)
                snapshot = build_context_snapshot(data)
                if current_hhmm == "08:00":
                    prompt = (
                        f"[SCHEDULED MORNING CHECK-IN at {time_label}]\n"
                        "Send Evan a polished, articulate, and motivating good-morning message as her bestie (2 to 3 well-crafted bubbles using ||). "
                        "Share a brief, intriguing factual insight from science, engineering, or history to start the morning thoughtfully, only reference a class if natural, and end on a warm complete statement without tacking on a question."
                    )
                else:
                    prompt = (
                        f"[SCHEDULED EVENING WRAP-UP at {time_label}]\n"
                        "Send Evan a calm, polished, reflective evening message as her bestie (2 to 3 well-crafted bubbles using ||). "
                        "Acknowledge what she accomplished today if relevant, offer a thoughtful closing reflection, encourage proper rest, and finish naturally without tacking on a question."
                    )
                try:
                    reply = await ask_dm_gemini(
                        prompt,
                        messages=load_shared_messages(),
                        background_context=f"{roleplay_tracker.mode_hint(False)}\n{snapshot}",
                    )
                    sent = await send_bubbles(context.bot, config.OWNER_USER_ID, reply)
                    if sent:
                        _record_evelyn_dm(reply, datetime.now(config.TIMEZONE))
                except QuotaExceededError:
                    logger.warning("Skipped %s anchor due to daily quota limit", current_hhmm)
                except Exception as exc:
                    logger.error("Failed anchor check-in: %s", exc)

        # B. Custom times requested in Owner DM
        reminders = load_reminders()
        updated = False
        remaining = []

        for r in reminders:
            if r.get("time") == current_hhmm and r.get("last_triggered_date") != today_str:
                if snapshot is None:
                    data = await fetch_autumn_data(now)
                    snapshot = build_context_snapshot(data)
                prompt = (
                    f"[REQUESTED CHECK-IN at {time_label}]\n"
                    f"Evan specifically asked you to check on her now about: {r.get('reason', 'her progress')}.\n"
                    "Send 2 polished, encouraging, and supportive bestie check-in bubbles (use || to separate bubbles)."
                )
                try:
                    reply = await ask_dm_gemini(
                        prompt,
                        messages=load_shared_messages(),
                        background_context=f"{roleplay_tracker.mode_hint(False)}\n{snapshot}",
                    )
                    sent = await send_bubbles(context.bot, config.OWNER_USER_ID, reply)
                    if sent:
                        _record_evelyn_dm(reply, datetime.now(config.TIMEZONE))
                except QuotaExceededError:
                    logger.warning("Skipped custom reminder due to daily quota limit")
                except Exception as exc:
                    logger.error("Failed custom reminder check-in: %s", exc)

                if r.get("recurring"):
                    r["last_triggered_date"] = today_str
                    remaining.append(r)
                updated = True
            else:
                remaining.append(r)

        if updated:
            save_reminders(remaining)


async def random_progress_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every 20 minutes for warm, low-pressure spontaneous Owner DM check-ins."""
    now = datetime.now(config.TIMEZONE)

    # Quiet hours: 11:30 PM to 7:30 AM (protect sleep)
    if (
        (now.hour == 23 and now.minute >= 30)
        or now.hour < 7
        or (now.hour == 7 and now.minute < 30)
    ):
        return

    async with get_chat_lock("shared_stream"):
        state = load_state()
        last_iso = state.get("last_user_msg_iso")
        if last_iso:
            try:
                last_dt = datetime.fromisoformat(last_iso)
                if now - last_dt < timedelta(minutes=config.COOLDOWN_MINUTES):
                    return
            except ValueError:
                pass

        if random.random() > config.RANDOM_CHECK_CHANCE:
            return

        # Avoid piling up unanswered spontaneous check-ins when Evan is away
        shared = load_shared_messages()
        dm_msgs = [m for m in shared if m.get("chat_id") == config.OWNER_USER_ID or m.get("chat_type") == "dm"]
        unanswered = 0
        for entry in reversed(dm_msgs):
            if entry.get("role") == "evelyn":
                unanswered += 1
            else:
                break
        if unanswered >= config.MAX_UNANSWERED_RANDOM_CHECKINS:
            return

        today_str = now.strftime("%Y-%m-%d")
        data = await fetch_autumn_data(now)

        # Do not interrupt if a calendar class or event is currently in progress
        cal_rows = data.get("cal_rows") or []
        if is_event_active_now(cal_rows, now, today_str):
            return

        time_label = now.strftime("%A, %I:%M %p")
        snapshot = build_context_snapshot(data)
        decision_prompt = (
            f"[SPONTANEOUS CHECK-IN at {time_label}]\n"
            "Decide whether to send Evan a polished, fluent, and intellectually engaging message as her bestie matching the time of day "
            "(clear-headed and motivated in the morning, analytical and curious in the afternoon, calm and reflective late at night). "
            "Include a concrete, accurate factual insight from science, engineering, coding, history, or literature and conclude naturally without tacking on a question.\n"
            "RULES:\n"
            "- Never nag, scold, or bring up tutorials.\n"
            "- If messaging feels repetitive or poorly timed right now, reply strictly: SKIP\n"
            "- Otherwise write 2 to 3 well-developed bubbles separated by ||."
        )

        try:
            reply = await ask_dm_gemini(
                decision_prompt,
                messages=load_shared_messages(),
                background_context=f"{roleplay_tracker.mode_hint(False)}\n{snapshot}",
            )
        except QuotaExceededError:
            logger.info("Skipping spontaneous check-in due to daily quota limit")
            return
        except Exception as exc:
            logger.error("Random check-in Gemini call failed: %s", exc)
            return

        cleaned = clean_reply(reply or "")
        if cleaned and cleaned.upper() != "SKIP":
            sent = await send_bubbles(context.bot, config.OWNER_USER_ID, reply)
            if sent:
                _record_evelyn_dm(reply, datetime.now(config.TIMEZONE))

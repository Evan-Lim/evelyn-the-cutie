"""Read-only Supabase client for Autumn (STRICTLY OWNER DM ONLY)."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any

import httpx

from core import config
from core.storage import format_daily_tasks_block

logger = logging.getLogger("evelyn.supabase")

# Allowed read-only tables (explicitly excludes task_items and task_columns)
ALLOWED_TABLES = frozenset(
    {
        "study_ledger",
        "steps_ledger",
        "calendar_events_cache",
        "daily_notes",
    }
)


def is_supabase_configured() -> bool:
    return (
        bool(config.SUPABASE_URL)
        and bool(config.SUPABASE_ANON_KEY)
        and "YOUR_PROJECT_ID" not in config.SUPABASE_URL
        and "YOUR_SUPABASE_ANON_KEY" not in config.SUPABASE_ANON_KEY
    )


async def supabase_get(
    http: httpx.AsyncClient, table: str, params: dict[str, str]
) -> list[dict[str, Any]] | None:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"Disallowed Supabase table: {table}")

    url = f"{config.SUPABASE_URL.rstrip('/')}/rest/v1/{table}"
    headers = {
        "apikey": config.SUPABASE_ANON_KEY,
        "Authorization": f"Bearer {config.SUPABASE_ANON_KEY}",
    }
    try:
        resp = await http.get(url, headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, list) else []
    except Exception as exc:
        logger.warning("Supabase read failed for table '%s': %s", table, exc)
        return None


def parse_event_datetime(raw_value: str | None, fallback_date: str) -> datetime | None:
    if not raw_value or not isinstance(raw_value, str):
        return None
    val = raw_value.strip()
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=config.TIMEZONE)
        return dt.astimezone(config.TIMEZONE)
    except ValueError:
        pass
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            t = datetime.strptime(val, fmt)
            d = datetime.strptime(fallback_date, "%Y-%m-%d")
            return d.replace(
                hour=t.hour, minute=t.minute, second=t.second, tzinfo=config.TIMEZONE
            )
        except ValueError:
            continue
    return None


def format_event_line(ev: dict[str, Any], today_str: str) -> str:
    title = (ev.get("title") or "Untitled event").strip()
    location = (ev.get("location") or "").strip()
    if ev.get("is_all_day"):
        time_part = "All day"
    else:
        start_dt = parse_event_datetime(ev.get("start_time"), today_str)
        end_dt = parse_event_datetime(ev.get("end_time"), today_str)
        if start_dt and end_dt:
            s = start_dt.strftime("%I:%M %p").lstrip("0")
            e = end_dt.strftime("%I:%M %p").lstrip("0")
            time_part = f"{s} to {e}"
        elif start_dt:
            time_part = start_dt.strftime("%I:%M %p").lstrip("0")
        elif ev.get("start_time"):
            time_part = str(ev["start_time"])
        else:
            time_part = "Time not set"

    line = f"{time_part}: {title}"
    if location:
        line += f" ({location})"
    return line


def is_event_active_now(events: list[dict[str, Any]], now: datetime, today_str: str) -> bool:
    for ev in events:
        if ev.get("is_all_day"):
            continue
        start_dt = parse_event_datetime(ev.get("start_time"), today_str)
        end_dt = parse_event_datetime(ev.get("end_time"), today_str)
        if start_dt and end_dt and start_dt <= now <= end_dt:
            return True
    return False


async def fetch_autumn_data(now: datetime) -> dict[str, Any]:
    """Fetches study_ledger, steps_ledger, calendar_events_cache, and daily_notes for today."""
    today_str = now.strftime("%Y-%m-%d")
    if not is_supabase_configured():
        return {"configured": False, "today_str": today_str}

    async with httpx.AsyncClient(timeout=10.0) as http:
        study_rows, steps_rows, cal_rows, note_rows = await asyncio.gather(
            supabase_get(
                http,
                "study_ledger",
                {"select": "date,actual_hours,target_hours,source", "date": f"eq.{today_str}"},
            ),
            supabase_get(
                http,
                "steps_ledger",
                {"select": "date,actual_steps,target_steps,source", "date": f"eq.{today_str}"},
            ),
            supabase_get(
                http,
                "calendar_events_cache",
                {
                    "select": "title,start_time,end_time,date_str,is_all_day,location",
                    "date_str": f"eq.{today_str}",
                    "order": "start_time.asc",
                    "limit": "20",
                },
            ),
            supabase_get(
                http,
                "daily_notes",
                {"select": "date,title,mood,content", "date": f"eq.{today_str}"},
            ),
        )

    return {
        "configured": True,
        "today_str": today_str,
        "study_rows": study_rows,
        "steps_rows": steps_rows,
        "cal_rows": cal_rows,
        "note_rows": note_rows,
    }


async def fetch_today_calendar(now: datetime) -> list[dict[str, Any]] | None:
    """Fetches today's calendar_events_cache rows for /schedule (Owner DM only)."""
    today_str = now.strftime("%Y-%m-%d")
    if not is_supabase_configured():
        return None
    async with httpx.AsyncClient(timeout=10.0) as http:
        return await supabase_get(
            http,
            "calendar_events_cache",
            {
                "select": "title,start_time,end_time,date_str,is_all_day,location",
                "date_str": f"eq.{today_str}",
                "order": "start_time.asc",
                "limit": "20",
            },
        )


def build_context_snapshot(data: dict[str, Any]) -> str:
    today_str = data["today_str"]
    lines = [f"[LIVE CONTEXT SNAPSHOT - {today_str}]"]

    if not data.get("configured"):
        lines.append("- Autumn Supabase: not configured yet")
    else:
        study_rows = data.get("study_rows")
        if study_rows is None:
            lines.append("- Study: (could not read study_ledger)")
        elif study_rows:
            row = study_rows[0]
            lines.append(
                f"- Study: {row.get('actual_hours', 0)}h / {row.get('target_hours', '?')}h target"
            )
        else:
            lines.append("- Study: No entry logged yet today")

        steps_rows = data.get("steps_rows")
        if steps_rows is None:
            lines.append("- Steps: (could not read steps_ledger)")
        elif steps_rows:
            row = steps_rows[0]
            lines.append(
                f"- Steps: {row.get('actual_steps', 0)} / {row.get('target_steps', '?')} target"
            )
        else:
            lines.append("- Steps: No entry logged yet today")

        cal_rows = data.get("cal_rows")
        if cal_rows is None:
            lines.append("- Calendar Events Today: (could not read calendar_events_cache)")
        elif cal_rows:
            lines.append(f"- Calendar Events Today ({len(cal_rows)}):")
            for ev in cal_rows:
                lines.append(f"  - {format_event_line(ev, today_str)}")
        else:
            lines.append("- Calendar Events Today: None listed")

        note_rows = data.get("note_rows")
        if note_rows:
            note = note_rows[0]
            mood = note.get("mood") or "not set"
            snippet = (note.get("content") or "").strip().replace("\n", " ")[:180]
            note_line = f"- Daily Note (mood: {mood})"
            if snippet:
                note_line += f": {snippet}"
            lines.append(note_line)

    lines.extend(format_daily_tasks_block(today_str))
    return "\n".join(lines)

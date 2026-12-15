"""Sliding-window RPM guard and daily RPD quota manager with Owner DM reserve."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import time
from typing import Literal

from core import config

logger = logging.getLogger("evelyn.quota")

QuotaLane = Literal["dm", "group", "group_chime"]


class QuotaManager:
    """Protects Gemini free-tier limits (500 RPD, 15 RPM) with Owner priority."""

    def __init__(
        self,
        quota_file: Path | None = None,
        *,
        daily_limit: int | None = None,
        owner_reserve: int | None = None,
        chime_in_daily_cap: int | None = None,
        rpm_soft_cap: int | None = None,
    ) -> None:
        self.quota_file = quota_file or config.QUOTA_FILE
        self.daily_limit = config.DAILY_QUOTA_LIMIT if daily_limit is None else daily_limit
        self.owner_reserve = config.OWNER_DAILY_RESERVE if owner_reserve is None else owner_reserve
        self.chime_in_daily_cap = (
            config.GROUP_CHIME_IN_DAILY_CAP if chime_in_daily_cap is None else chime_in_daily_cap
        )
        self.rpm_soft_cap = config.RPM_SOFT_CAP if rpm_soft_cap is None else rpm_soft_cap

        self._lock = asyncio.Lock()
        self._rpm_timestamps: deque[float] = deque()
        self._state = self._load_or_reset()

    def _current_quota_date(self, now: datetime | None = None) -> str:
        dt = now or datetime.now(config.QUOTA_TIMEZONE)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=config.QUOTA_TIMEZONE)
        else:
            dt = dt.astimezone(config.QUOTA_TIMEZONE)
        return dt.strftime("%Y-%m-%d")

    def _load_or_reset(self, now: datetime | None = None) -> dict:
        today = self._current_quota_date(now)
        if self.quota_file.exists():
            try:
                with open(self.quota_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("date") == today:
                    return {
                        "date": today,
                        "dm": int(data.get("dm", 0)),
                        "group": int(data.get("group", 0)),
                    }
            except Exception as exc:
                logger.warning("Could not read quota file: %s", exc)
        return {"date": today, "dm": 0, "group": 0}

    def _persist(self) -> None:
        self.quota_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.quota_file.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._state, f, indent=2)
        os.replace(tmp, self.quota_file)

    def _ensure_date_current(self, now: datetime | None = None) -> None:
        today = self._current_quota_date(now)
        if self._state.get("date") != today:
            self._state = {"date": today, "dm": 0, "group": 0}
            self._persist()

    def _prune_rpm(self, now_mono: float) -> None:
        cutoff = now_mono - 60.0
        while self._rpm_timestamps and self._rpm_timestamps[0] <= cutoff:
            self._rpm_timestamps.popleft()

    @property
    def group_daily_cap(self) -> int:
        return max(0, self.daily_limit - self.owner_reserve)

    def can_use_daily(self, lane: QuotaLane, now: datetime | None = None) -> bool:
        self._ensure_date_current(now)
        total = self._state["dm"] + self._state["group"]
        if lane == "dm":
            return total < self.daily_limit
        if lane == "group_chime":
            return total < min(self.group_daily_cap, self.chime_in_daily_cap)
        return total < self.group_daily_cap

    async def acquire(
        self,
        lane: QuotaLane,
        *,
        wait_for_rpm: bool = True,
        max_wait_seconds: float = 5.0,
    ) -> bool:
        """
        Attempts to reserve 1 Gemini API request slot.
        Returns True if permitted, False if blocked by daily reserve or RPM cap.
        """
        async with self._lock:
            self._ensure_date_current()
            if not self.can_use_daily(lane):
                logger.info(
                    "Quota blocked for lane=%s (dm=%d, group=%d, total=%d/%d)",
                    lane,
                    self._state["dm"],
                    self._state["group"],
                    self._state["dm"] + self._state["group"],
                    self.daily_limit,
                )
                return False

            now_mono = time.monotonic()
            self._prune_rpm(now_mono)

            if len(self._rpm_timestamps) >= self.rpm_soft_cap:
                if lane == "group_chime" or not wait_for_rpm:
                    logger.info("RPM soft cap (%d) hit; skipping lane=%s", self.rpm_soft_cap, lane)
                    return False

                # Wait briefly until a slot opens or cap wait time
                oldest = self._rpm_timestamps[0]
                needed_wait = max(0.5, 60.0 - (now_mono - oldest) + 0.1)
                if needed_wait > max_wait_seconds:
                    if lane == "group":
                        logger.info("RPM soft cap hit; skipping group call (wait %.1fs)", needed_wait)
                        return False
                    await asyncio.sleep(min(needed_wait, max_wait_seconds))
                else:
                    await asyncio.sleep(needed_wait)

                now_mono = time.monotonic()
                self._prune_rpm(now_mono)
                if len(self._rpm_timestamps) >= self.rpm_soft_cap and lane != "dm":
                    return False

            # Record usage
            self._rpm_timestamps.append(now_mono)
            if lane == "dm":
                self._state["dm"] += 1
            else:
                self._state["group"] += 1
            self._persist()
            return True

    def get_status(self) -> dict:
        self._ensure_date_current()
        self._prune_rpm(time.monotonic())
        dm_used = self._state["dm"]
        group_used = self._state["group"]
        total = dm_used + group_used
        return {
            "date_pt": self._state["date"],
            "dm_used": dm_used,
            "group_used": group_used,
            "total_used": total,
            "daily_limit": self.daily_limit,
            "remaining_total": max(0, self.daily_limit - total),
            "group_daily_cap": self.group_daily_cap,
            "group_remaining": max(0, self.group_daily_cap - total),
            "owner_reserve": self.owner_reserve,
            "rpm_current": len(self._rpm_timestamps),
            "rpm_soft_cap": self.rpm_soft_cap,
        }


quota_manager = QuotaManager()

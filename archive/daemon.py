"""pulse-archive's loop: the disk guard every DISK_GUARD_INTERVAL_S, the prune once a day.

The prune runs at the first check at or after ARCHIVE_PRUNE_AT (local time, ARCHIVE_TIMEZONE)
on a day it hasn't run yet. "Has it run today" comes from pipeline_events (kind archive_prune),
so a restart neither skips nor repeats a night (one missed while the job was down runs at the
next check). The very first prune (none on record) waits for ARCHIVE_PRUNE_AT, so deploying the
job never deletes anything in the middle of the day. An error is logged and retried at the next
check; the loop never dies.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, time as dtime, timezone
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import text

from archive.retention import disk_guard, prune_all
from core.settings import Settings, get_settings

log = structlog.get_logger()

CHECK_S = 60.0


def prune_time(s: Settings) -> dtime:
    hh, mm = s.archive_prune_at.split(":")
    return dtime(int(hh), int(mm))


def last_prune_day(tz: ZoneInfo, engine=None):
    from core.db import get_engine
    with (engine or get_engine()).connect() as c:
        t = c.execute(text("SELECT max(ts) FROM pipeline_events WHERE kind = 'archive_prune'")).scalar()
    return t.astimezone(tz).date() if t else None


def prune_due(now: datetime, s: Settings, last_day, started: datetime | None = None) -> bool:
    """`last_day`: the local day of the last prune on record (None: never). `started`: when this
    job started (a first-ever prune waits for a prune time after it)."""
    tz = ZoneInfo(s.archive_timezone)
    local = now.astimezone(tz)
    if local.time() < prune_time(s) or last_day == local.date():
        return False
    if last_day is None and started is not None:
        st = started.astimezone(tz)
        return st.date() < local.date() or st.time() < prune_time(s)
    return True


def run(stop: threading.Event) -> None:
    s = get_settings()
    tz = ZoneInfo(s.archive_timezone)
    prune_time(s)                                  # fail fast on a bad ARCHIVE_PRUNE_AT
    log.info("archive job running", prune_at=s.archive_prune_at, timezone=s.archive_timezone,
             text_days=s.archive_text_retention_days, audio_days=s.archive_audio_retention_days,
             min_free_pct=s.disk_guard_min_free_pct)
    started = datetime.now(timezone.utc)
    last_guard = 0.0
    last_day = None
    known = False
    while not stop.is_set():
        try:
            if time.monotonic() - last_guard >= s.disk_guard_interval_s or last_guard == 0.0:
                last_guard = time.monotonic()
                disk_guard()
            if not known:
                last_day, known = last_prune_day(tz), True
            now = datetime.now(timezone.utc)
            if prune_due(now, s, last_day, started):
                prune_all(now)
                last_day = now.astimezone(tz).date()
        except Exception:  # noqa: BLE001 - the database down: try again at the next check
            known = False
            log.warning("archive job step failed; retrying", exc_info=True)
        stop.wait(CHECK_S)

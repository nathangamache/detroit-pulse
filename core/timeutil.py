"""Time windows for the API: absolute start/end (local time by default) or a lookback, and
opaque paging cursors."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from core.settings import get_settings

# An `end` this close to now (or later) is "now": the live answer, with its live proof.
LIVE_SLACK = timedelta(seconds=60)


class WindowError(ValueError):
    pass


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().archive_timezone)


def parse_time(v: str, name: str = "time") -> datetime:
    """ISO 8601 date or date-time. Without an offset (or Z) it is local time in ARCHIVE_TIMEZONE
    (America/Detroit); a bare date is that day's local midnight. Returns an aware UTC datetime."""
    s = (v or "").strip()
    if not s or len(s) > 40:
        raise WindowError(f"{name} must be an ISO 8601 date or date-time")
    try:
        if len(s) == 10:
            t = datetime.combine(date.fromisoformat(s), time(0, 0))
        else:
            t = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError as e:
        raise WindowError(f"{name} must be an ISO 8601 date or date-time (e.g. 2026-12-17T18:00, local "
                          f"{get_settings().archive_timezone}, or with an offset)") from e
    if t.tzinfo is None:
        t = t.replace(tzinfo=tz())          # zoneinfo picks the first of an ambiguous (DST) hour
    return t.astimezone(timezone.utc)


def local_iso(t: datetime | None) -> str | None:
    """`t` as local time with its offset, e.g. 2026-12-17T20:41:13-05:00."""
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(tz()).isoformat(timespec="seconds")


def max_lookback_minutes() -> int:
    """How far back a window may reach: the text retention plus a day."""
    return (get_settings().archive_text_retention_days + 1) * 1440


@dataclass
class Window:
    since: datetime
    until: datetime | None          # None: up to now (the live answer)
    absolute: bool                  # start or end was given

    @property
    def historical(self) -> bool:
        return self.until is not None

    def end(self, now: datetime) -> datetime:
        return self.until or now

    def minutes(self, now: datetime) -> float:
        return (self.end(now) - self.since).total_seconds() / 60.0


def resolve_window(start: str | None, end: str | None, since_minutes: int, now: datetime) -> Window:
    """`start`/`end` (either, both or neither) and `since_minutes` (the lookback, used when there
    is no `start`: back from `end`, or from now). An end in the future, or within LIVE_SLACK of
    now, is now. The window may not be longer than max_lookback_minutes()."""
    cap = max_lookback_minutes()
    if not 1 <= since_minutes <= cap:
        raise WindowError(f"since_minutes must be between 1 and {cap}")
    until = parse_time(end, "end") if end else None
    if until is not None and until >= now - LIVE_SLACK:
        until = None
    since = parse_time(start, "start") if start else (until or now) - timedelta(minutes=since_minutes)
    stop = until or now
    if since >= stop:
        raise WindowError("start must be before end (and before now)")
    if (stop - since) > timedelta(minutes=cap):
        raise WindowError(f"the window may be at most {cap // 1440} days long")
    return Window(since=since, until=until, absolute=bool(start or end))


# ── cursors ─────────────────────────────────────────────────────────────────

def encode_cursor(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d, separators=(",", ":"), default=str).encode()).decode().rstrip("=")


def decode_cursor(c: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(c + "=" * (-len(c) % 4))
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError
        return d
    except (ValueError, TypeError) as e:
        raise WindowError("cursor is not one this API returned") from e


def cursor_time(d: dict) -> datetime:
    try:
        t = datetime.fromisoformat(str(d["t"]))
    except (KeyError, ValueError) as e:
        raise WindowError("cursor is not one this API returned") from e
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

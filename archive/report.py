"""Growth report: how fast each kind of data grows per day, and how long the disk lasts at the
configured retention (`python -m archive report`)."""
from __future__ import annotations

import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text

from archive.retention import AUDIO_EXTS, disk_usage
from core.settings import Settings, get_settings

# (label, table, time expression)
KINDS = [
    ("transcripts (all recordings)", "transcript_chunks", 'coalesce(captured_at, "timestamp")'),
    ("EOT/HOT packets", "rail_telemetry", "ts"),
    ("detector readouts", "rail_detector_events", "ts"),
    ("incidents", "incidents", "opened_at"),
    ("receiver squelch samples", "receiver_squelch", "at"),
    ("liveness runs", "liveness", "up_since"),
    ("pipeline events", "pipeline_events", "ts"),
    ("llm usage", "llm_usage", "ts"),
]
GB = 1e9


def _engine():
    from core.db import get_engine
    return get_engine()


def audio_by_day(root: Path, tz: ZoneInfo) -> dict[date, tuple[int, int]]:
    """Local day -> (files, bytes) of the recordings on disk (by file mtime)."""
    out: dict[date, list[int]] = defaultdict(lambda: [0, 0])
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if Path(f).suffix.lower() not in AUDIO_EXTS:
                continue
            try:
                st = os.stat(os.path.join(dirpath, f))
            except OSError:
                continue
            d = datetime.fromtimestamp(st.st_mtime, tz).date()
            out[d][0] += 1
            out[d][1] += st.st_size
    return {d: (v[0], v[1]) for d, v in out.items()}


def build(days: int = 14, s: Settings | None = None, engine=None, now: datetime | None = None) -> dict:
    """Per kind: rows, size, span, average rows and bytes per day over the last `days` full local
    days. Audio: the same from the files. Disk: free space, the guard threshold, and the projection."""
    s = s or get_settings()
    eng = engine or _engine()
    tz = ZoneInfo(s.archive_timezone)
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(tz).date()
    first = today - timedelta(days=days)
    start = datetime.combine(first, datetime.min.time(), tz)
    end = datetime.combine(today, datetime.min.time(), tz)
    kinds = []
    with eng.connect() as c:
        db_bytes = int(c.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0)
        for label, table, ts in KINDS:
            r = c.execute(text(f"""SELECT count(*), min({ts}), max({ts}),
                                          count(*) FILTER (WHERE {ts} >= :a AND {ts} < :b),
                                          pg_total_relation_size('{table}')
                                     FROM {table}"""), {"a": start, "b": end}).first()
            rows, oldest, newest, recent, size = int(r[0]), r[1], r[2], int(r[3]), int(r[4])
            per_row = size / rows if rows else 0.0
            per_day = recent / days
            kinds.append({"kind": label, "table": table, "rows": rows, "bytes": size,
                          "oldest": oldest.isoformat() if oldest else None,
                          "newest": newest.isoformat() if newest else None,
                          "rows_per_day": round(per_day, 1), "bytes_per_day": round(per_day * per_row)})
    root = Path(s.sdr_watch_dir)
    by_day = audio_by_day(root, tz) if root.is_dir() else {}
    recent_days = [by_day.get(first + timedelta(days=i), (0, 0)) for i in range(days)]
    audio_bytes = sum(v[1] for v in by_day.values())
    audio_per_day = sum(v[1] for v in recent_days) / days
    files_per_day = sum(v[0] for v in recent_days) / days
    probe = root if root.exists() else root.parent
    total, free, used = disk_usage(probe)
    guard_free = total * s.disk_guard_min_free_pct / 100.0

    text_per_day = sum(k["bytes_per_day"] for k in kinds)
    pulse_now = db_bytes + audio_bytes
    # Steady state at the configured retention: a year of text, two weeks of audio.
    steady = text_per_day * s.archive_text_retention_days + audio_per_day * s.archive_audio_retention_days
    growth = text_per_day + audio_per_day                     # until each kind reaches its retention
    headroom = free - guard_free
    if steady - pulse_now <= headroom:
        lasts = "indefinitely: Pulse levels off below the disk guard threshold"
        days_left = None
    else:
        days_left = round(headroom / growth) if growth > 0 else None
        lasts = f"about {days_left} days until the disk guard threshold" if days_left else "unknown"
    return {
        "generated_at": now.isoformat(), "timezone": s.archive_timezone,
        "averaged_over": {"days": days, "from": first.isoformat(), "to": (today - timedelta(days=1)).isoformat()},
        "retention": {"text_days": s.archive_text_retention_days, "audio_days": s.archive_audio_retention_days,
                      "disk_guard_min_free_pct": s.disk_guard_min_free_pct},
        "database": {"bytes": db_bytes, "kinds": kinds, "text_bytes_per_day": round(text_per_day)},
        "audio": {"dir": str(root), "bytes": audio_bytes, "files": sum(v[0] for v in by_day.values()),
                  "bytes_per_day": round(audio_per_day), "files_per_day": round(files_per_day, 1),
                  "oldest_day": min(by_day).isoformat() if by_day else None},
        "disk": {"total": total, "free": free, "used": used, "free_pct": round(100.0 * free / total, 2) if total else None,
                 "guard_free_bytes": round(guard_free)},
        "projection": {
            "pulse_bytes_now": pulse_now, "growth_bytes_per_day": round(growth),
            "steady_state_bytes": round(steady),
            "audio_steady_state_bytes": round(audio_per_day * s.archive_audio_retention_days),
            "text_steady_state_bytes": round(text_per_day * s.archive_text_retention_days),
            "headroom_to_guard_bytes": round(headroom),
            "disk_lasts": lasts, "days_until_guard": days_left,
            "note": "Pulse's own data only; other services on this disk are not projected.",
        },
    }


def render(r: dict) -> str:
    def gb(b):
        return f"{b / GB:,.3f} GB" if b >= 1e8 else f"{b / 1e6:,.1f} MB"
    lines = [f"Pulse archive growth (per day = average of {r['averaged_over']['days']} full days "
             f"{r['averaged_over']['from']} to {r['averaged_over']['to']}, {r['timezone']})", ""]
    lines.append(f"{'kind':<30} {'rows':>9} {'size':>11} {'rows/day':>9} {'size/day':>10}  oldest")
    for k in r["database"]["kinds"]:
        lines.append(f"{k['kind']:<30} {k['rows']:>9,} {gb(k['bytes']):>11} {k['rows_per_day']:>9,.0f} "
                     f"{gb(k['bytes_per_day']):>10}  {(k['oldest'] or '-')[:10]}")
    a = r["audio"]
    lines.append(f"{'audio files':<30} {a['files']:>9,} {gb(a['bytes']):>11} {a['files_per_day']:>9,.0f} "
                 f"{gb(a['bytes_per_day']):>10}  {a['oldest_day'] or '-'}")
    d, p, t = r["disk"], r["projection"], r["retention"]
    lines += ["", f"database total {gb(r['database']['bytes'])}; text and telemetry grow "
                  f"{gb(r['database']['text_bytes_per_day'])}/day, audio {gb(a['bytes_per_day'])}/day",
              f"disk: {gb(d['total'])} total, {gb(d['free'])} free ({d['free_pct']} %); the guard acts below "
              f"{t['disk_guard_min_free_pct']} % ({gb(d['guard_free_bytes'])} free)",
              f"at the retention ({t['text_days']} days text, {t['audio_days']} days audio) Pulse levels off at "
              f"{gb(p['steady_state_bytes'])} (text {gb(p['text_steady_state_bytes'])}, audio "
              f"{gb(p['audio_steady_state_bytes'])}); it holds {gb(p['pulse_bytes_now'])} now",
              f"the disk lasts {p['disk_lasts']} ({p['note']})"]
    return "\n".join(lines)

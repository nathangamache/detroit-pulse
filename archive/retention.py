"""Retention: the nightly prune and the disk guard (docs/archive.md).

  text and telemetry  ARCHIVE_TEXT_RETENTION_DAYS (365): transcript_chunks (with recordings that
                      have no text), rail_telemetry, rail_detector_events, incidents, liveness,
                      receiver_squelch, pipeline_events, llm_usage; expired geocode_cache rows
  audio               ARCHIVE_AUDIO_RETENTION_DAYS (14): the recording files under SDR_WATCH_DIR.
                      The row and its transcript stay; audio_deleted_at records when the file went.
  disk guard          below DISK_GUARD_MIN_FREE_PCT (15 %) free on the audio volume's filesystem:
                      warn, then delete the oldest recordings first (whatever their age) until it
                      is back above the threshold. Text is never deleted to free disk.

Only recordings whose row is finished (status done or error: transcribed, no speech, or given
up after MAX_ATTEMPTS) are deleted, so nothing waiting for Whisper loses its audio. Files no row
claims (recordings of a disabled channel, which are never ingested) are deleted once they are a
week past the audio retention. Nothing outside SDR_WATCH_DIR is ever touched, and neither is a
file still being written (`.tmp`).

Every run is recorded in pipeline_events (kind archive_prune / disk_low / disk_guard).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import structlog
from sqlalchemy import text

from core.settings import Settings, get_settings

log = structlog.get_logger()

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}
DELETE_BATCH = 5000
AUDIO_BATCH = 500
ORPHAN_GRACE = timedelta(days=7)
TERMINAL = ("done", "error")

# (table, time expression, extra condition): what the text retention deletes, in this order
TEXT_TABLES: list[tuple[str, str, str]] = [
    ("rail_detector_events", "ts", ""),
    ("transcript_chunks", 'coalesce(captured_at, "timestamp")', f"AND status IN {TERMINAL}"),
    ("incidents", "last_updated", ""),
    ("rail_telemetry", "ts", ""),
    ("liveness", "last_seen", ""),
    ("receiver_squelch", "at", ""),
    ("pipeline_events", "ts", ""),
    ("llm_usage", "ts", ""),
]


@dataclass
class AudioResult:
    files: int = 0
    bytes: int = 0
    missing: int = 0             # the row pointed at a file that was already gone
    orphans: int = 0
    orphan_bytes: int = 0
    skipped_outside: int = 0     # an audio_path outside SDR_WATCH_DIR: never deleted
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["errors"] = self.errors[:20]
        return d


def _engine():
    from core.db import get_engine
    return get_engine()


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def record_event(kind: str, detail: dict, engine=None) -> None:
    try:
        with (engine or _engine()).begin() as c:
            c.execute(text("INSERT INTO pipeline_events (kind, detail) VALUES (:k, CAST(:d AS jsonb))"),
                      {"k": kind, "d": json.dumps(detail, default=str)})
    except Exception:  # noqa: BLE001 - a log row must never break the prune
        log.warning("could not record pipeline event", kind=kind, exc_info=True)


# ── text and telemetry ──────────────────────────────────────────────────────

def prune_text(cutoff: datetime, *, dry_run: bool = False, engine=None) -> dict[str, int]:
    """Delete rows older than `cutoff` from every TEXT_TABLES table, in batches. Returns rows
    deleted (or, dry run, that would be) per table."""
    eng = engine or _engine()
    out: dict[str, int] = {}
    for table, ts, extra in TEXT_TABLES:
        cond = f"{ts} < :cutoff {extra}"
        if dry_run:
            with eng.connect() as c:
                out[table] = int(c.execute(text(f"SELECT count(*) FROM {table} WHERE {cond}"),
                                           {"cutoff": cutoff}).scalar() or 0)
            continue
        n = 0
        while True:
            with eng.begin() as c:
                k = c.execute(text(f"""DELETE FROM {table} WHERE ctid = ANY(ARRAY(
                                         SELECT ctid FROM {table} WHERE {cond} LIMIT {DELETE_BATCH}))"""),
                              {"cutoff": cutoff}).rowcount or 0
            n += k
            if k < DELETE_BATCH:
                break
        out[table] = n
    if dry_run:
        with eng.connect() as c:
            out["geocode_cache"] = int(c.execute(text(
                "SELECT count(*) FROM geocode_cache WHERE expires_at < now()")).scalar() or 0)
    else:
        with eng.begin() as c:
            out["geocode_cache"] = c.execute(text("DELETE FROM geocode_cache WHERE expires_at < now()")).rowcount or 0
    return out


# ── audio ───────────────────────────────────────────────────────────────────

def _delete_rows_audio(rows, root: Path, res: AudioResult, dry_run: bool) -> list[str]:
    """Delete the files of `rows` (chunk_id, audio_path); returns the chunk_ids to mark."""
    done = []
    for cid, path in rows:
        p = Path(path)
        if not _inside(p, root):
            res.skipped_outside += 1
            continue
        try:
            size = p.stat().st_size
        except FileNotFoundError:
            res.missing += 1
            done.append(str(cid))
            continue
        except OSError as e:
            res.errors.append(f"{p.name}: {e}")
            continue
        if not dry_run:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                res.errors.append(f"{p.name}: {e}")
                continue
        res.files += 1
        res.bytes += size
        done.append(str(cid))
    return done


def _mark_deleted(c, ids: list[str]) -> None:
    if ids:
        c.execute(text("UPDATE transcript_chunks SET audio_deleted_at = now() "
                       "WHERE chunk_id = ANY(CAST(:ids AS uuid[]))"), {"ids": ids})


def prune_audio(cutoff: datetime | None, *, root: Path | None = None, until_free_pct: float | None = None,
                dry_run: bool = False, engine=None, s: Settings | None = None) -> AudioResult:
    """Delete finished recordings captured before `cutoff`, oldest first. With `until_free_pct`
    (the disk guard) `cutoff` may be None: stop as soon as the filesystem has that much free."""
    s = s or get_settings()
    eng = engine or _engine()
    root = Path(root or s.sdr_watch_dir)
    res = AudioResult()
    after = None                 # keyset: (ts, chunk_id) of the last row looked at
    while True:
        if until_free_pct is not None and not dry_run and free_pct(root) >= until_free_pct:
            break
        where = ["audio_path IS NOT NULL", "audio_deleted_at IS NULL", f"status IN {TERMINAL}"]
        params: dict = {"lim": AUDIO_BATCH}
        if cutoff is not None:
            where.append('coalesce(captured_at, "timestamp") < :cutoff')
            params["cutoff"] = cutoff
        if after is not None:
            where.append('(coalesce(captured_at, "timestamp"), chunk_id) > (:at, CAST(:aid AS uuid))')
            params["at"], params["aid"] = after
        with eng.connect() as c:
            rows = c.execute(text(f"""SELECT chunk_id, audio_path, coalesce(captured_at, "timestamp") AS t
                                        FROM transcript_chunks WHERE {' AND '.join(where)}
                                       ORDER BY coalesce(captured_at, "timestamp"), chunk_id LIMIT :lim"""),
                             params).all()
        if not rows:
            break
        after = (rows[-1][2], str(rows[-1][0]))
        if until_free_pct is not None and not dry_run:
            # the guard deletes in small steps so it stops close to the threshold
            for i in range(0, len(rows), 50):
                ids = _delete_rows_audio([(r[0], r[1]) for r in rows[i:i + 50]], root, res, dry_run)
                with eng.begin() as c:
                    _mark_deleted(c, ids)
                if free_pct(root) >= until_free_pct:
                    return res
            continue
        ids = _delete_rows_audio([(r[0], r[1]) for r in rows], root, res, dry_run)
        if not dry_run:
            with eng.begin() as c:
                _mark_deleted(c, ids)
    return res


def sweep_orphans(older_than: datetime, *, root: Path | None = None, dry_run: bool = False,
                  engine=None, s: Settings | None = None, res: AudioResult | None = None) -> AudioResult:
    """Delete recording files older than `older_than` that no unfinished row needs: files no row
    claims (never ingested), and files whose row says they were already deleted. Then remove
    empty day folders."""
    s = s or get_settings()
    eng = engine or _engine()
    root = Path(root or s.sdr_watch_dir)
    res = res or AudioResult()
    if not root.is_dir():
        return res
    limit = older_than.timestamp()
    old: list[tuple[Path, int]] = []
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            if p.suffix.lower() not in AUDIO_EXTS:
                continue                          # .tmp (being written), sidecars, anything else
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_mtime < limit:
                old.append((p, st.st_size))
    for i in range(0, len(old), 1000):
        part = old[i:i + 1000]
        keys = [str(p.resolve()) for p, _ in part]
        with eng.connect() as c:
            rows = {r[0]: (r[1], r[2]) for r in c.execute(text(
                "SELECT source_key, status, audio_deleted_at FROM transcript_chunks "
                "WHERE source_key = ANY(CAST(:k AS text[]))"), {"k": keys}).all()}
        for (p, size), key in zip(part, keys, strict=True):
            row = rows.get(key)
            if row is not None and row[1] is None:
                continue                          # claimed and not deleted: prune_audio decides
            if not dry_run:
                try:
                    p.unlink()
                except OSError as e:
                    res.errors.append(f"{p.name}: {e}")
                    continue
            res.orphans += 1
            res.orphan_bytes += size
    if not dry_run:
        for dirpath, dirs, files in os.walk(root, topdown=False):
            d = Path(dirpath)
            if d == root or files or dirs:
                continue
            try:
                if d.stat().st_mtime < limit:
                    d.rmdir()
            except OSError:
                pass
    return res


# ── disk ────────────────────────────────────────────────────────────────────

def disk_usage(path: Path) -> tuple[int, int, int]:
    """(total, free for unprivileged use, used) bytes of the filesystem holding `path`."""
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return total, free, total - st.f_bfree * st.f_frsize


def free_pct(path: Path) -> float:
    total, free, _ = disk_usage(path)
    return 100.0 * free / total if total else 100.0


def disk_guard(*, dry_run: bool = False, engine=None, s: Settings | None = None) -> dict:
    """Check free space; below DISK_GUARD_MIN_FREE_PCT, warn and delete the oldest recordings
    until it is 1 point above it (or no finished recording is left)."""
    s = s or get_settings()
    root = Path(s.sdr_watch_dir)
    probe = root if root.exists() else root.parent
    pct = free_pct(probe)
    out = {"free_pct": round(pct, 2), "min_free_pct": s.disk_guard_min_free_pct, "action": "none"}
    if pct >= s.disk_guard_min_free_pct:
        return out
    log.warning("disk low: deleting the oldest recordings", free_pct=round(pct, 2),
                min_free_pct=s.disk_guard_min_free_pct, dry_run=dry_run)
    res = prune_audio(None, root=root, until_free_pct=s.disk_guard_min_free_pct + 1.0, dry_run=dry_run,
                      engine=engine, s=s)
    after = free_pct(probe)
    out.update({"action": "pruned_audio", "deleted": res.to_dict(), "free_pct_after": round(after, 2)})
    if after < s.disk_guard_min_free_pct and not dry_run:
        log.error("disk still low after deleting every finished recording; text is never deleted for space",
                  free_pct=round(after, 2))
        out["still_low"] = True
    record_event("disk_low", out, engine)
    return out


# ── the nightly run ─────────────────────────────────────────────────────────

def prune_all(now: datetime | None = None, *, dry_run: bool = False, engine=None, s: Settings | None = None) -> dict:
    s = s or get_settings()
    now = now or datetime.now(timezone.utc)
    text_cutoff = now - timedelta(days=s.archive_text_retention_days)
    audio_cutoff = now - timedelta(days=s.archive_audio_retention_days)
    audio = prune_audio(audio_cutoff, dry_run=dry_run, engine=engine, s=s)
    sweep_orphans(audio_cutoff - ORPHAN_GRACE, dry_run=dry_run, engine=engine, s=s, res=audio)
    rows = prune_text(text_cutoff, dry_run=dry_run, engine=engine)
    out = {"at": now.isoformat(), "dry_run": dry_run,
           "text_retention_days": s.archive_text_retention_days, "text_cutoff": text_cutoff.isoformat(),
           "audio_retention_days": s.archive_audio_retention_days, "audio_cutoff": audio_cutoff.isoformat(),
           "rows_deleted": rows, "audio": audio.to_dict()}
    log.info("archive prune", **{k: v for k, v in out.items() if k != "at"})
    if not dry_run:
        record_event("archive_prune", out, engine)
    return out

"""Durable writes: queue in memory, spill to a local spool file, replay on recovery.

A write that Postgres can't take right now (down, restarting, or too busy: a connection error,
a statement or lock timeout) is not lost and doesn't stop the stage that made it:

  submit(items)   writes them at once when nothing is waiting and the database answers.
                  Otherwise they are queued behind what is already waiting (order kept).
  memory          up to SPOOL_MEMORY_MAX items; beyond that, and whenever a replay attempt
                  fails, they go to <SPOOL_DIR>/<kind>.jsonl (appended, flushed and fsynced)
  replay()        (the replayer thread, every SPOOL_REPLAY_INTERVAL_S, and the owner before it
                  reads new input) applies the file first, then memory, in batches, each batch
                  in one transaction. What is applied is removed from the file. A batch the
                  database rejects for a reason other than being unavailable is applied item
                  by item, and the items it still rejects go to <kind>.rejected.jsonl (logged),
                  so one bad item never blocks the rest.

Every kind's apply function must be idempotent (INSERT ... ON CONFLICT DO NOTHING on a unique key,
an UPDATE that sets the same values), so a replay after a crash or restart, or a batch applied
twice, never creates duplicates. Items still only in memory are lost if the process dies (not
on SIGTERM: run_pipeline spills them). So each owner keeps its input until its items are
durable: sdr_files' audio files stay on disk and are found again, traintap saves its CSV offset
only after a spill, and a lost transcript only means Whisper runs again on that file.

The ingest heartbeat (core/liveness.py) is never spooled. A source with items waiting doesn't
beat, because its beat would claim rows are in the database that aren't yet. So an outage shows
as a gap in the liveness history, and /v1/rail/activity says "can't confirm" for it, never quiet.
"""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import exc as sa_exc

from core.settings import get_settings

log = structlog.get_logger()

Apply = Callable[[Any, list[dict]], Any]      # (connection in a transaction, items) -> result

REPLAY_BATCH = 500
MEMORY_HARD_MAX = 200_000                      # only when the spool file can't be written either

_registry: dict[str, "Spool"] = {}
_registry_lock = threading.Lock()


def is_unavailable(e: BaseException) -> bool:
    """Is `e` the database being down or too busy (worth queueing and retrying), rather than a
    bad item or a bug?"""
    if isinstance(e, (sa_exc.OperationalError, sa_exc.InterfaceError, sa_exc.TimeoutError)):
        return True
    if isinstance(e, sa_exc.DBAPIError) and e.connection_invalidated:
        return True
    return isinstance(e, (ConnectionError, TimeoutError))


class Spool:
    def __init__(self, kind: str, apply: Apply, directory: Path | None = None,
                 memory_max: int | None = None, engine=None):
        s = get_settings()
        self.kind = kind
        self._apply = apply
        self.dir = Path(directory or s.spool_dir)
        self.path = self.dir / f"{kind}.jsonl"
        self.rejected_path = self.dir / f"{kind}.rejected.jsonl"
        self.memory_max = s.spool_memory_max if memory_max is None else memory_max
        self._engine = engine
        self._mem: list[dict] = []
        self._lock = threading.RLock()
        self.queued_total = 0                  # items that had to wait (this process)
        self.replayed_total = 0
        self.rejected_total = 0
        self._warned_down = False

    # ── internals ───────────────────────────────────────────────────────────
    def _eng(self):
        if self._engine is not None:
            return self._engine
        from core.db import get_engine
        return get_engine()

    def _run(self, items: list[dict]) -> Any:
        with self._eng().begin() as c:
            return self._apply(c, items)

    def _file_has_items(self) -> bool:
        try:
            return self.path.stat().st_size > 0
        except OSError:
            return False

    def _read_file(self) -> list[dict]:
        out: list[dict] = []
        try:
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        # a line cut short by a crash mid-append: nothing after it was fsynced
                        log.warning("spool: unreadable line skipped", kind=self.kind)
        except FileNotFoundError:
            pass
        return out

    def _write_lines(self, path: Path, items: list[dict], mode: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, mode, encoding="utf-8") as f:
            for it in items:
                f.write(json.dumps(it, default=str, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _rewrite_file(self, remaining: list[dict]) -> None:
        if not remaining:
            try:
                with open(self.path, "w"):
                    pass
            except FileNotFoundError:
                pass
            return
        tmp = self.path.with_suffix(".jsonl.tmp")
        self._write_lines(tmp, remaining, "w")
        os.replace(tmp, self.path)

    def _reject(self, items: list[dict], err: BaseException) -> None:
        self.rejected_total += len(items)
        log.error("spool: items rejected by the database, kept aside", kind=self.kind, n=len(items),
                  error=str(err)[:300], file=str(self.rejected_path))
        try:
            self._write_lines(self.rejected_path, items, "a")
        except OSError:
            log.error("spool: can't write the rejected file either", kind=self.kind)

    def _apply_batch(self, batch: list[dict]) -> bool:
        """Apply one batch; False if the database is unavailable (nothing more can be done now)."""
        try:
            self._run(batch)
            return True
        except Exception as e:  # noqa: BLE001
            if is_unavailable(e):
                return False
            err = e
        # Not an outage: find the items the database rejects, keep the rest.
        bad: list[dict] = []
        for it in batch:
            try:
                self._run([it])
            except Exception as e:  # noqa: BLE001
                if is_unavailable(e):
                    return False
                bad.append(it)
                err = e
        if bad:
            self._reject(bad, err)
        return True

    # ── API ─────────────────────────────────────────────────────────────────
    def pending(self) -> int:
        """Items waiting (memory, plus 1 if the file has any)."""
        with self._lock:
            return len(self._mem) + (1 if self._file_has_items() else 0)

    def submit(self, items: list[dict]) -> Any:
        """Write `items` now if possible. Returns apply()'s result, or None when they were queued
        (they will be written by a replay)."""
        if not items:
            return None
        with self._lock:
            if not self._mem and not self._file_has_items():
                try:
                    out = self._run(items)
                    if self._warned_down:
                        self._warned_down = False
                    return out
                except Exception as e:  # noqa: BLE001
                    if not is_unavailable(e):
                        raise
                    if not self._warned_down:
                        self._warned_down = True
                        log.warning("database unavailable: writes are queued", kind=self.kind,
                                    error=str(e).splitlines()[0][:200])
            self._mem.extend(items)
            self.queued_total += len(items)
            if len(self._mem) >= self.memory_max:
                self.spill()
            return None

    def spill(self) -> bool:
        """Move what is queued in memory to the spool file. False if the file can't be written
        (the items then stay in memory, up to MEMORY_HARD_MAX)."""
        with self._lock:
            if not self._mem:
                return True
            try:
                self._write_lines(self.path, self._mem, "a")
            except OSError as e:
                log.error("spool: can't write the spool file; keeping items in memory", kind=self.kind,
                          file=str(self.path), error=str(e), queued=len(self._mem))
                if len(self._mem) > MEMORY_HARD_MAX:
                    drop = len(self._mem) - MEMORY_HARD_MAX
                    log.error("spool: memory queue full, oldest items dropped", kind=self.kind, n=drop)
                    del self._mem[:drop]
                return False
            self._mem.clear()
            return True

    def replay(self) -> bool:
        """Apply everything waiting, file first, then memory. True when nothing is left waiting."""
        with self._lock:
            if self._file_has_items():
                items = self._read_file()
                done = 0
                while done < len(items):
                    batch = items[done:done + REPLAY_BATCH]
                    if not self._apply_batch(batch):
                        break
                    done += len(batch)
                if done:
                    self.replayed_total += done
                    self._rewrite_file(items[done:])
                    log.info("spool: replayed", kind=self.kind, n=done, left=len(items) - done)
                if done < len(items):
                    self.spill()
                    return False
            while self._mem:
                batch = self._mem[:REPLAY_BATCH]
                if not self._apply_batch(batch):
                    self.spill()
                    return False
                del self._mem[:len(batch)]
                self.replayed_total += len(batch)
            if self._warned_down:
                self._warned_down = False
                log.info("database back: queued writes replayed", kind=self.kind)
            return True

    def status(self) -> dict:
        with self._lock:
            try:
                size = self.path.stat().st_size
            except OSError:
                size = 0
            return {"kind": self.kind, "in_memory": len(self._mem), "file_bytes": size,
                    "queued_total": self.queued_total, "replayed_total": self.replayed_total,
                    "rejected_total": self.rejected_total}


def get_spool(kind: str, apply: Apply) -> Spool:
    """The process's spool for `kind` (created on first use)."""
    with _registry_lock:
        sp = _registry.get(kind)
        if sp is None:
            sp = _registry[kind] = Spool(kind, apply)
        return sp


def all_spools() -> list[Spool]:
    with _registry_lock:
        return list(_registry.values())


def reset_spools() -> None:
    """Tests: forget every spool (their files are left alone)."""
    with _registry_lock:
        _registry.clear()


def replay_all() -> bool:
    ok = True
    for sp in all_spools():
        try:
            ok = sp.replay() and ok
        except Exception:  # noqa: BLE001 - the replayer must never die
            log.warning("spool replay failed", kind=sp.kind, exc_info=True)
            ok = False
    return ok


def spill_all() -> None:
    for sp in all_spools():
        sp.spill()


def run_replayer(stop: threading.Event) -> None:
    """Replay every spool every SPOOL_REPLAY_INTERVAL_S until `stop`; spill memory on the way out."""
    interval = get_settings().spool_replay_interval_s
    while not stop.is_set():
        if any(sp.pending() for sp in all_spools()):
            replay_all()
        stop.wait(interval)
    spill_all()

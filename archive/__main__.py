"""The archive job (pulse-archive): nightly prune, disk guard, growth report.

    python -m archive run                 # the daemon: disk guard every DISK_GUARD_INTERVAL_S,
                                          # prune once a day at ARCHIVE_PRUNE_AT (ARCHIVE_TIMEZONE)
    python -m archive prune [--dry-run]   # one prune now
    python -m archive guard [--dry-run]   # one disk check now
    python -m archive report [--json] [--days N]
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading

from core.logging import setup_logging


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m archive")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    for name in ("prune", "guard"):
        p = sub.add_parser(name)
        p.add_argument("--dry-run", action="store_true")
    rp = sub.add_parser("report")
    rp.add_argument("--json", action="store_true")
    rp.add_argument("--days", type=int, default=14)
    a = ap.parse_args(argv)
    setup_logging()
    if a.cmd == "run":
        from archive.daemon import run
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        run(stop)
        return 0
    if a.cmd == "prune":
        from archive.retention import prune_all
        print(json.dumps(prune_all(dry_run=a.dry_run), indent=2, default=str))
        return 0
    if a.cmd == "guard":
        from archive.retention import disk_guard
        print(json.dumps(disk_guard(dry_run=a.dry_run), indent=2, default=str))
        return 0
    from archive.report import build, render
    r = build(days=a.days)
    print(json.dumps(r, indent=2, default=str) if a.json else render(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())

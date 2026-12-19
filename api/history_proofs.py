"""Proofs for a past window (an `end` before now), from the archived liveness history.

The live verdict (api/routes/v1.py) also reads the receivers' heartbeat files *now*; a past window
can only use what was recorded then (core/liveness.py): the runs of each receiver and ingest
source, and the squelch samples. The rules are the live ones (api/rail_verdicts.py):

* ingest: one run of the source, able to see its input (not blind), from before the window start
  to the window end or later;
* a covering channel: one run of its receiver that listened to the channel (its channel list,
  or a plain heartbeat), with a start marker, from before the window start to the window end
  or later. A restart in the window ends a run, so it can't be bridged. For rail voice, the
  receiver must also have squelch counters (a stats file carrying channel_squelch_counter: a
  channel missing from the run's counters had 0 openings, since zeros are left out);
* anything recorded in the window that can't be tied to a channel blocks quiet, as live.

`coverage_intervals` lists, per component, when in a window its history shows it up (and the
gaps), for rail_history.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import text

from api import rail_verdicts
from core.config_files import RAIL_VOICE_KINDS, Channel
from core.liveness import Run
from core.receivers import SQUELCH_COUNTER, heard_pairs, heard_via, iso, pairs_problem, reported_freqs


def _utc(t: datetime) -> datetime:
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def runs_between(conn, components: list[str], since: datetime, until: datetime) -> dict[str, list[Run]]:
    """Every run of `components` overlapping [since, until], oldest first."""
    out: dict[str, list[Run]] = {c: [] for c in components}
    if not components:
        return out
    rows = conn.execute(text("""SELECT component, up_since, last_seen, fingerprint, detail FROM liveness
                                WHERE component = ANY(CAST(:cs AS text[])) AND last_seen >= :since
                                  AND up_since <= :until
                                ORDER BY component, up_since"""),
                        {"cs": list(components), "since": since, "until": until}).mappings()
    for r in rows:
        out[r["component"]].append(Run(r["component"], _utc(r["up_since"]), _utc(r["last_seen"]),
                                       r["fingerprint"] or "", dict(r["detail"] or {})))
    return out


def last_seen_before(conn, components: list[str], before: datetime) -> dict[str, datetime]:
    """Each component's newest beat before `before` (absent: none on record)."""
    if not components:
        return {}
    rows = conn.execute(text("""SELECT component, max(last_seen) FROM liveness
                                WHERE component = ANY(CAST(:cs AS text[])) AND last_seen < :b GROUP BY 1"""),
                        {"cs": list(components), "b": before}).all()
    return {r[0]: _utc(r[1]) for r in rows}


def _intervals(runs: list[Run], since: datetime, until: datetime) -> list[tuple[datetime, datetime]]:
    return [(max(r.up_since, since), min(r.last_seen, until)) for r in runs]


def _spans(iv: list[tuple[datetime, datetime]]) -> str:
    shown = ", ".join(f"{iso(a)} to {iso(b)}" for a, b in iv[:4])
    return shown + (f" and {len(iv) - 4} more" if len(iv) > 4 else "")


def ingest_proof(source: str, runs: list[Run], since: datetime, until: datetime) -> tuple[rail_verdicts.IngestProof, list[Run]]:
    """The ingest stage's side of the proof for [since, until], and its runs in the window."""
    seeing = [r for r in runs if not r.fingerprint.startswith("blind:")]
    full = next((r for r in seeing if r.up_since <= since and r.last_seen >= until), None)
    if full is not None:
        return rail_verdicts.IngestProof(source, up_since=full.up_since, checked_at=full.last_seen), runs
    if not runs:
        gap = f"ingest ({source}) has no heartbeat history in the window: Pulse wasn't running or recording it"
    elif not seeing:
        gap = f"ingest ({source}) couldn't see its input during the window ({runs[0].fingerprint[len('blind:'):]})"
    else:
        gap = (f"ingest ({source}) heartbeat history covers only {_spans(_intervals(seeing, since, until))} "
               "of the window (it was down or restarted in between)")
    return rail_verdicts.IngestProof(source, gap=gap), runs


def _recorder_problem(ch: Channel, run: Run, chans: dict[str, Channel]) -> str | None:
    if not run.is_stats:
        return ("its receiver writes a plain heartbeat with no squelch counters, so Pulse can't check that what "
                "it heard reached it as recordings")
    counters = run.detail.get("counters") or {}
    if not any(k.startswith(SQUELCH_COUNTER + "{") for k in counters):
        return ("the receiver's stats history has no squelch counters, so Pulse can't check that what it heard "
                "reached it as recordings")
    if not heard_pairs(run.pairs, ch, chans):
        return "the receiver's channel list in the window has no entry for this channel"
    return None


def channel_proof(ch: Channel, covers: bool, runs: list[Run], since: datetime, until: datetime,
                  chans: dict[str, Channel], last_before: datetime | None) -> rail_verdicts.ChannelProof:
    """Channel `ch`'s receiver side of the proof for [since, until]; `runs`: its receiver's runs
    overlapping the window; `last_before`: its newest beat before the window, if any."""
    listening = [r for r in runs if r.covers(ch, chans)]
    full = next((r for r in listening if r.up_since <= since and r.last_seen >= until and r.started), None) or \
        next((r for r in listening if r.up_since <= since and r.last_seen >= until), None)
    state = "online" if listening else ("offline" if (runs or last_before) else "not_installed")
    base = dict(ch=ch, covers=covers, receiver_state=state, listened_in_window=bool(listening))
    if full is not None:
        pairs = full.pairs
        p = rail_verdicts.ChannelProof(
            **base, listening_since=full.up_since, heard_until=full.last_seen,
            reported_freqs=reported_freqs(pairs, ch) if pairs else [],
            problem=pairs_problem(pairs, ch, chans) if pairs else None,
            no_marker=not full.started,
            recorder=_recorder_problem(ch, full, chans) if ch.kind in RAIL_VOICE_KINDS else None)
        if p.no_marker:
            p.listening_since = p.heard_until = None
        return p
    if listening:
        gap = (f"the receiver's history shows it listening only {_spans(_intervals(listening, since, until))} "
               "of the window (a restart, a re-render or an outage in between)")
    elif runs:
        newest = runs[-1]
        rf = reported_freqs(newest.pairs, ch) if newest.pairs else []
        gap = (f"the receiver reported this channel on {', '.join(f'{f:g}' for f in rf)} MHz in the window, not "
               f"the configured {ch.freq_mhz:g} MHz" if rf else
               "the receiver was running in the window but not listening to this channel")
    elif last_before is not None:
        gap = f"receiver not heard during the window (last heard {iso(last_before)})"
    else:
        gap = "no receiver had ever reported by the end of the window"
    return rail_verdicts.ChannelProof(**base, gap=gap)


def set_via_uncovered(p: rail_verdicts.ChannelProof, runs: list[Run], covering: set[str],
                      chans: dict[str, Channel]) -> None:
    """As live: recordings of a covering channel filed under a channel that doesn't cover the
    point don't count here (`runs`: its receiver's runs in the window)."""
    if not (p.covers and p.listening_since is not None):
        return
    run = next((r for r in runs if r.up_since == p.listening_since), None)
    if run is not None and run.pairs:
        p.via_uncovered = [cid for cid in heard_via(run.pairs, p.ch, chans) if cid != p.ch.id and cid not in covering]


def coverage_intervals(runs: dict[str, list[Run]], since: datetime, until: datetime) -> list[dict]:
    """Per component: when its history shows it up in [since, until] (`up`, each a run: a new
    run means a restart or a gap), the gaps, and for receivers with a channel list, the channels."""
    out = []
    for comp, rs in sorted(runs.items()):
        ups = []
        for r in rs:
            a, b = max(r.up_since, since), min(r.last_seen, until)
            if b < a:
                continue
            u = {"from": iso(a), "to": iso(b)}
            if r.fingerprint.startswith("blind:"):
                u["blind"] = r.fingerprint[len("blind:"):]
            if comp.startswith("receiver:"):
                u["start_marker"] = bool(r.started)
            ups.append((a, b, u))
        gaps, t = [], since
        for a, b, _u in sorted(ups, key=lambda x: x[0]):
            if a > t:
                gaps.append({"from": iso(t), "to": iso(a), "minutes": round((a - t).total_seconds() / 60, 1)})
            t = max(t, b)
        if t < until:
            gaps.append({"from": iso(t), "to": iso(until), "minutes": round((until - t).total_seconds() / 60, 1)})
        covered = sum((b - a).total_seconds() for a, b, _u in ups)
        total = (until - since).total_seconds() or 1.0
        out.append({"component": comp, "up": [u for _a, _b, u in ups], "gaps": gaps,
                    "covered_pct": round(min(100.0, 100.0 * covered / total), 1)})
    return out

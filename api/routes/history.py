"""History endpoints (docs/archive.md, contract additions in docs/pulse-api.md):

  GET /v1/rail/history                 one timeline for a time range and a place (lat/lon) or a
                                       subdivision: transcripts, EOT/HOT status changes and detector
                                       readouts in time order, a summary of stops and starts, the
                                       window's verdicts, and when each receiver was listening
  GET /v1/rail/eot/{unit_id}/timeline  every packet of one EOT/HOT unit id in a time range, collapsed
                                       into status segments (or the packets themselves)

Times in: ISO 8601, local ARCHIVE_TIMEZONE (America/Detroit) unless they carry an offset. Times
out: UTC (`ts`) plus local (`ts_local`). Radio-derived text is `*_untrusted`, as everywhere in v1.
Results are paged oldest first: `next_cursor` (when there are more) continues the same query.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Query
from sqlalchemy import text

from api import history_proofs
from api.routes.v1 import (_bad, _channels, _iso, _line_label, _parse_iso, _sub_names, _utc_ts, contract_reason,
                           now_iso, rail_activity, transcript_out)
from core.config_files import RAIL_VOICE_KINDS, load_areas, load_subdivisions
from core.db import get_engine
from core.liveness import ingest_component, receiver_component
from core.receivers import channel_covers_point, on_railroad, on_subdivision
from core.settings import get_settings
from core.timeutil import WindowError, cursor_time, decode_cursor, encode_cursor, local_iso, resolve_window
from rail.timeline import GAP, LABEL, Packet, fmt_duration, segments, stops

router = APIRouter(prefix="/v1", tags=["v1"])

HISTORY_MAX_DAYS = 31           # one rail_history call; eot timelines may span the whole archive
KIND_ORDER = {"eot_status": 0, "detector": 1, "transcript": 2}


def _window(start, end, since_minutes, now, max_days: int | None = None):
    try:
        win = resolve_window(start, end, since_minutes, now)
    except WindowError as e:
        raise _bad(str(e)) from None
    if max_days and (win.end(now) - win.since) > timedelta(days=max_days):
        raise _bad(f"a rail_history window may be at most {max_days} days long: ask for it in parts")
    return win


def _cursor(cursor: str | None) -> dict | None:
    if not cursor:
        return None
    try:
        cur = decode_cursor(cursor)
        cursor_time(cur)
        return cur
    except WindowError as e:
        raise _bad(str(e)) from None


def _after(cur: dict | None, ts: datetime, key: str) -> bool:
    """Is an item (time `ts`, id `key`) after the cursor (ascending pages)?"""
    if not cur:
        return True
    t = cursor_time(cur)
    return ts > t or (ts == t and key not in set(cur.get("seen") or []))


def _page(items: list[dict], limit: int) -> tuple[list[dict], dict | None]:
    """`items` sorted oldest first (each with `_t` and `_k`): the first `limit`, and the cursor."""
    if len(items) <= limit:
        return items, None
    page = items[:limit]
    t = page[-1]["_t"]
    return page, {"t": _iso(t), "seen": [i["_k"] for i in page if i["_t"] == t]}


def _clean(items: list[dict]) -> list[dict]:
    return [{k: v for k, v in i.items() if not k.startswith("_")} for i in items]


def _packets(rows) -> list[Packet]:
    return [Packet(ts=_utc_ts(r["ts"]), unit_id=r["unit_id"], device=r["source"], status=r["status"],
                   emergency=bool(r["emergency"]), psi=r["brake_pipe_psig"], motion=r["motion"], id=r["id"])
            for r in rows]


def _seg_out(sg, prev_state: str | None) -> dict:
    out = {"ts": _iso(sg.start), "ts_local": local_iso(sg.start), "until": _iso(sg.end),
           "until_local": local_iso(sg.end), "kind": "eot_status", "device": sg.device,
           "unit_id": str(sg.unit_id) if sg.unit_id is not None else "", "state": sg.state,
           "state_label": LABEL[sg.state], "packets": sg.packets, "duration_s": round(sg.duration_s),
           "brake_pipe_psi": {"first": sg.psi_first, "last": sg.psi_last, "min": sg.psi_min, "max": sg.psi_max},
           "emergency": sg.state == "emergency"}
    if prev_state is not None:
        out["previous_state"] = prev_state
    if sg.after_gap:
        out["after_gap"] = True          # not heard for more than 15 min before this
    return out


def _in_window(packets: list[Packet], since: datetime):
    """Segments and stops of `packets` (read from GAP before `since`) that reach into the window."""
    segs = segments(packets)
    return [sg for sg in segs if sg.end >= since], [x for x in stops(segs) if (x.moved_at or x.end) >= since]


def _seg_events(segs, since: datetime | None = None) -> list[dict]:
    """Each segment as an `eot_status` event, with the same unit's previous state. One that began
    before `since` (the window start) is marked `began_before_window`."""
    prev: dict[tuple, str] = {}
    out = []
    for sg in segs:
        key = (sg.device, sg.unit_id)
        ev = _seg_out(sg, None if sg.after_gap else prev.get(key))
        at = sg.start
        if since is not None and sg.start < since:
            # in this state as the window opened: placed at the window start, with when it was first heard
            at = since
            ev.update({"ts": _iso(since), "ts_local": local_iso(since), "began_before_window": True,
                       "first_heard": _iso(sg.start), "first_heard_local": local_iso(sg.start)})
        ev["_t"], ev["_k"] = at, f"e:{sg.device}:{sg.unit_id}:{sg.first_id}"
        out.append(ev)
        prev[key] = sg.state
    return out


def _stop_out(st, since: datetime | None = None) -> dict:
    out = {"unit_id": str(st.unit_id) if st.unit_id is not None else "", "stopped_at": _iso(st.start),
           "stopped_at_local": local_iso(st.start), "states": st.states, "lowest_brake_pipe_psi": st.psi_min,
           "emergency": st.emergency, "duration_s": round(st.duration_s)}
    if since is not None and st.start < since:
        out["began_before_window"] = True
    if st.moved_at is not None:
        out["moved_at"], out["moved_at_local"] = _iso(st.moved_at), local_iso(st.moved_at)
    else:
        out["last_heard_stopped"], out["last_heard_stopped_local"] = _iso(st.end), local_iso(st.end)
    return out


def _hm(t: datetime) -> str:
    return local_iso(t)[11:16]


def _stop_sentence(st, since: datetime | None = None) -> str:
    what = "EMERGENCY stop" if st.emergency else "stopped"
    if since is not None and st.start < since:
        what = f"already {'in an EMERGENCY stop' if st.emergency else 'stopped'} as the window opened (since"
    brakes = ", ".join(LABEL[x].replace("stopped, ", "") for x in st.states if x != "emergency")
    psi = f", lowest {st.psi_min} psi" if st.psi_min is not None else ""
    if st.moved_at is not None:
        tail = f"moved again at {_hm(st.moved_at)} ({fmt_duration(st.duration_s)})"
    else:
        tail = f"still stopped when last heard at {_hm(st.end)} ({fmt_duration(st.duration_s)} or more)"
    at = f"{_hm(st.start)})" if what.startswith("already") else f"at {_hm(st.start)}"
    return f"unit {st.unit_id} {what} {at}{' (' + brakes + psi + ')' if brakes or psi else ''}, {tail}"


def _reason_labels(rows) -> list[dict]:
    weights: dict[str, dict] = {}
    for r in rows:
        label = contract_reason(r["reason"], r["raw_transcript"] or "", r["priority"])
        agg = weights.setdefault(label, {"w": 0.0, "ids": []})
        agg["w"] += 1.0 if r["extract_source"] == "claude" else 0.5
        agg["ids"].append(str(r["chunk_id"]))
    total = sum(v["w"] for v in weights.values()) or 1.0
    return sorted(({"label": k, "confidence": round(min(1.0, v["w"] / total), 2), "from_chunk_ids": v["ids"][:20]}
                   for k, v in weights.items()), key=lambda x: -x["confidence"])


@router.get("/rail/history")
def rail_history(start: str | None = None, end: str | None = None, since_minutes: int = Query(720),
                 lat: float | None = Query(None, ge=-90, le=90), lon: float | None = Query(None, ge=-180, le=180),
                 subdivision: str | None = None, railroad: str | None = None, limit: int = Query(200),
                 cursor: str | None = None):
    if not 1 <= limit <= 500:
        raise _bad("limit must be between 1 and 500")
    if (lat is None) != (lon is None):
        raise _bad("give both lat and lon, or neither")
    if lat is None and not (subdivision or "").strip():
        raise _bad("give a place: lat and lon, or a subdivision name from config/rail_channels(.local).yaml")
    s = get_settings()
    now = datetime.now(timezone.utc)
    cur = _cursor(cursor)
    win = _window(start, end, since_minutes, now, HISTORY_MAX_DAYS)
    since = (_parse_iso(cur.get("s")) if cur else None) or win.since
    until = win.end(now)
    rr = (railroad or "").strip().upper()
    all_subs = load_subdivisions()
    rr_subs = [sd for sd in all_subs if not rr or sd.railroad.upper() == rr]
    sd = None
    if subdivision and subdivision.strip():
        sd = next((x for x in rr_subs if x.matches(subdivision, exact=True)), None)
        if sd is None and lat is None:
            known = ", ".join(_line_label(x.railroad, x.name) for x in rr_subs) or "none configured"
            raise _bad(f"no monitored subdivision is called {subdivision.strip()!r} (known: {known})")
    if lat is None:
        if sd.center is not None:
            lat, lon = sd.center
        elif sd.bbox is not None:
            lat, lon = (sd.bbox.south + sd.bbox.north) / 2, (sd.bbox.west + sd.bbox.east) / 2
        else:
            raise _bad(f"the {sd.name} subdivision has no area on record; give lat and lon")
    chans = _channels()
    areas = load_areas()
    # The channels for the place: those covering the point (as rail_activity_near), and for a
    # subdivision also those on its line.
    real = [c for c in chans.values() if c.enabled and not c.is_example]
    voice = [c for c in real if c.kind in RAIL_VOICE_KINDS and on_railroad(c, railroad, rr_subs)
             and (channel_covers_point(c, lat, lon, rr_subs, areas) or (sd is not None and on_subdivision(c, sd)))]
    eot_chans = [c for c in real if c.kind == "eot"
                 and (channel_covers_point(c, lat, lon, all_subs, areas) or (sd is not None and on_subdivision(c, sd)))]
    ids, eot_ids = [c.id for c in voice], [c.id for c in eot_chans]
    subs_here = [x for x in rr_subs if x.near(lat, lon)] or ([sd] if sd else [])
    receivers = sorted({c.receiver_name for c in voice + eot_chans if c.receiver_name})
    components = [receiver_component(n) for n in receivers] + [ingest_component("sdr_files"),
                                                                 ingest_component("traintap")]
    p = {"ids": ids, "eot": eot_ids, "since": since, "until": until, "subs": _sub_names(subs_here),
         "ctx": since - GAP}
    with get_engine().connect() as c:
        tx = c.execute(text("""
            SELECT chunk_id, channel_id, feed_id, captured_at, "timestamp", raw_transcript, asr_avg_logprob,
                   incident_id, rail->>'reason_label' AS reason, priority, extract_source
              FROM transcript_chunks
             WHERE channel_id = ANY(CAST(:ids AS text[]))
               AND coalesce(captured_at, "timestamp") BETWEEN :since AND :until
               AND raw_transcript IS NOT NULL AND raw_transcript <> ''
             ORDER BY coalesce(captured_at, "timestamp"), chunk_id"""), p).mappings().all() if ids else []
        rec = dict(c.execute(text("""
            SELECT CASE WHEN status = 'error' THEN 'error' WHEN status = 'done' THEN 'no_speech' ELSE 'pending' END,
                   count(*)
              FROM transcript_chunks
             WHERE channel_id = ANY(CAST(:ids AS text[])) AND coalesce(raw_transcript, '') = ''
               AND coalesce(captured_at, "timestamp") BETWEEN :since AND :until GROUP BY 1"""), p).all()) if ids else {}
        det = c.execute(text("""
            SELECT id, ts, detector_name, railroad, subdivision, milepost, track, axle_count, speed_mph,
                   temperature_f, result, alarms, raw_text, channel_id
              FROM rail_detector_events
             WHERE ts BETWEEN :since AND :until
               AND (channel_id = ANY(CAST(:ids AS text[])) OR lower(subdivision) = ANY(CAST(:subs AS text[])))
             ORDER BY ts, id"""), p).mappings().all()
        pk = c.execute(text("""
            SELECT id, ts, source, unit_id, brake_pipe_psig, motion, emergency, status FROM rail_telemetry
             WHERE ts BETWEEN :ctx AND :until AND source IN ('EOT', 'HOT') AND channel = ANY(CAST(:eot AS text[]))
             ORDER BY ts, id"""), p).mappings().all() if eot_ids else []
        runs = history_proofs.runs_between(c, components, since, until)

    events: list[dict] = []
    for r in tx:
        t = transcript_out(dict(r), chans)
        ts = _utc_ts(r["captured_at"] or r["timestamp"])
        ev = {"ts": t.pop("ts"), "ts_local": local_iso(ts), "kind": "transcript", **t}
        if r["reason"]:
            ev["reason_label"] = contract_reason(r["reason"], r["raw_transcript"], r["priority"])
        ev["_t"], ev["_k"] = ts, f"t:{r['chunk_id']}"
        events.append(ev)
    for d in det:
        alarms = d["alarms"] or []
        defects = [a.get("type") if isinstance(a, dict) else str(a) for a in alarms]
        if d["result"] == "integrity_failure":
            defects = defects or ["integrity_failure"]
        ts = _utc_ts(d["ts"])
        ev = {"ts": _iso(ts), "ts_local": local_iso(ts), "kind": "detector", "detector": d["detector_name"] or "detector",
              "railroad": d["railroad"], "subdivision": d["subdivision"],
              "milepost": None if d["milepost"] is None else f"{float(d['milepost']):g}", "track": d["track"],
              "axles": d["axle_count"], "speed_mph": d["speed_mph"], "temperature_f": d["temperature_f"],
              "result": d["result"], "defects": defects, "raw_untrusted": d["raw_text"] or "",
              "_t": ts, "_k": f"d:{d['id']}"}
        events.append({k: v for k, v in ev.items() if v is not None})
    # Packets from GAP before the window give each unit's state as the window opens; segments that
    # ended before it are left out, and one that began before it says so.
    segs, st = _in_window(_packets(pk), since)
    pk = [r for r in pk if _utc_ts(r["ts"]) >= since]
    events += _seg_events(segs, since)
    events.sort(key=lambda e: (e["_t"], KIND_ORDER[e["kind"]], e["_k"]))
    page, nxt = _page([e for e in events if _after(cur, e["_t"], e["_k"])], limit)

    # The window's verdicts: rail_activity_near's, for the same point and window.
    act = rail_activity(lat, lon, win, now, subdivision=sd.name if sd else subdivision, railroad=railroad, limit=1)
    units: dict[str, dict] = {}
    for sg in segs:
        u = units.setdefault(f"{sg.device}:{sg.unit_id}", {
            "unit_id": str(sg.unit_id) if sg.unit_id is not None else "", "device": sg.device,
            "first_heard": _iso(sg.start), "first_heard_local": local_iso(sg.start), "packets": 0})
        u["packets"] += sg.packets
        u["last_heard"], u["last_heard_local"], u["last_state"] = _iso(sg.end), local_iso(sg.end), sg.state
    emerg = [_seg_out(sg, None) for sg in segs if sg.state == "emergency"]
    low = sum(1 for e in events if e["kind"] == "transcript" and e.get("low_confidence"))
    place = (_line_label(sd.railroad, sd.name) if sd else f"{lat:.4f}, {lon:.4f}")
    unread = sum(rec.values())
    parts = [f"{place}, {local_iso(since)[:16].replace('T', ' ')} to {local_iso(until)[:16].replace('T', ' ')} "
             f"({s.archive_timezone}): {len(tx)} rail transmission(s)"
             + (f" ({low} low-confidence)" if low else "")
             + f", {unread} recording(s) without text, {len(det)} detector readout(s), {len(pk)} EOT/HOT packet(s) "
             f"from {len(units)} unit(s)."]
    if st:
        shown = "; ".join(_stop_sentence(x, since) for x in st[:6])
        parts.append(f"Stops ({len(st)}): {shown}" + (f"; and {len(st) - 6} more" if len(st) > 6 else "") + ".")
    elif units:
        parts.append("No EOT unit was heard stopped for a minute or more.")
    if emerg:
        parts.append(f"EMERGENCY brake applications: {len(emerg)} (see summary.emergencies).")
    verdicts = act.get("verdicts") or {}
    parts.append(f"Rail voice: {verdicts.get('rail_voice', {}).get('state', 'unknown')}; "
                 f"EOT/HOT: {verdicts.get('eot', {}).get('state', 'unknown')}.")
    labels = _reason_labels([r for r in tx if r["reason"]])
    out = {
        "generated_at": now_iso(), "timezone": s.archive_timezone, "historical": win.historical,
        "window": {"start": _iso(since), "end": _iso(until), "start_local": local_iso(since),
                   "end_local": local_iso(until)},
        "place": {k: v for k, v in {"subdivision": sd.name if sd else None, "railroad": sd.railroad if sd else None,
                                    "lat": lat, "lon": lon}.items() if v is not None},
        "channels": [{"feed_id": ch.id, "channel": ch.label, "kind": "eot" if ch.kind == "eot" else "voice",
                      "frequency_mhz": ch.freq_mhz} for ch in voice + eot_chans],
        "counts": {"transcripts": len(tx), "low_confidence": low, "recordings_without_text": unread,
                   "recordings_without_text_by_kind": {k: int(rec.get(k, 0)) for k in ("pending", "error", "no_speech")},
                   "detector_readouts": len(det), "eot_packets": len(pk), "eot_units": len(units),
                   "eot_status_changes": len(segs), "events": len(events)},
        "summary": {"text": " ".join(parts), "stops": [_stop_out(x, since) for x in st],
                    "starts": [{"unit_id": str(x.unit_id), "moved_at": _iso(x.moved_at),
                                "moved_at_local": local_iso(x.moved_at), "after_stop_s": round(x.duration_s)}
                               for x in st if x.moved_at is not None],
                    "emergencies": emerg, "units": sorted(units.values(), key=lambda u: u["first_heard"]),
                    "reason_labels": labels},
        "verdicts": verdicts,
        "coverage": {"note": (act.get("coverage") or {}).get("note"),
                     "components": history_proofs.coverage_intervals(runs, since, until),
                     "how_to_read": "`components[].up` is when Pulse's heartbeat history shows a receiver or the "
                                    "ingest stage running; a stretch with no messages inside `up` for every component "
                                    "is quiet only if the verdict says so, and inside a gap it is no coverage."},
        "events": _clean(page),
    }
    if nxt:
        out["next_cursor"] = encode_cursor({**nxt, "s": _iso(since)})
    return out


@router.get("/rail/eot/{unit_id}/timeline")
def eot_unit_timeline(unit_id: int, start: str | None = None, end: str | None = None,
                      since_minutes: int = Query(1440), detail: str = Query("segments"),
                      limit: int = Query(200), cursor: str | None = None):
    if not 0 <= unit_id <= 2**31:
        raise _bad("unit_id must be a non-negative integer")
    if detail not in ("segments", "packets"):
        raise _bad("detail must be segments or packets")
    if not 1 <= limit <= 1000:
        raise _bad("limit must be between 1 and 1000")
    s = get_settings()
    now = datetime.now(timezone.utc)
    cur = _cursor(cursor)
    win = _window(start, end, since_minutes, now)
    since = (_parse_iso(cur.get("s")) if cur else None) or win.since
    until = win.end(now)
    p = {"u": unit_id, "since": since, "until": until, "ctx": since - GAP}
    with get_engine().connect() as c:
        pk = c.execute(text("""
            SELECT id, ts, source, unit_id, brake_pipe_psig, motion, marker_light, emergency, status, batt_cond,
                   arm_status, channel
              FROM rail_telemetry
             WHERE unit_id = :u AND source IN ('EOT', 'HOT') AND ts BETWEEN :ctx AND :until
             ORDER BY ts, id"""), p).mappings().all()
        last_before = c.execute(text("""SELECT max(ts) FROM rail_telemetry
                                        WHERE unit_id = :u AND source IN ('EOT', 'HOT') AND ts < :since"""), p).scalar()
        first_after = c.execute(text("""SELECT min(ts) FROM rail_telemetry
                                        WHERE unit_id = :u AND source IN ('EOT', 'HOT') AND ts > :until"""), p).scalar()
        eot_receivers = sorted({ch.receiver_name for ch in _channels().values()
                                if ch.kind == "eot" and ch.enabled and ch.receiver_name}) or ["traintap-eot"]
        runs = history_proofs.runs_between(c, [receiver_component(n) for n in eot_receivers]
                                           + [ingest_component("traintap")], since, until)
    segs, st = _in_window(_packets(pk), since)
    pk = [r for r in pk if _utc_ts(r["ts"]) >= since]
    if detail == "segments":
        items = _seg_events(segs, since)
    else:
        battery = {"OK": "ok", "Low": "weak", "Very Low": "low"}
        items = []
        for r in pk:
            ts = _utc_ts(r["ts"])
            row = {"ts": _iso(ts), "ts_local": local_iso(ts), "device": r["source"], "brake_pipe_psi": r["brake_pipe_psig"],
                   "motion": r["motion"], "marker_light": r["marker_light"], "status": r["status"],
                   "emergency": bool(r["emergency"]), "battery": battery.get(r["batt_cond"] or ""),
                   "armed": (r["arm_status"] == "Armed") if r["arm_status"] else None, "_t": ts, "_k": f"p:{r['id']}"}
            items.append({k: v for k, v in row.items() if v is not None})
    page, nxt = _page([i for i in items if _after(cur, i["_t"], i["_k"])], limit)
    parts = []
    if not pk:
        parts.append(f"No packets from unit {unit_id} between {local_iso(since)} and {local_iso(until)}.")
        if last_before:
            parts.append(f"Last heard before that at {local_iso(last_before)}.")
        if first_after:
            parts.append(f"Next heard at {local_iso(first_after)}.")
    else:
        parts.append(f"Unit {unit_id}: {len(pk)} packet(s) from {local_iso(_utc_ts(pk[0]['ts']))} to "
                     f"{local_iso(_utc_ts(pk[-1]['ts']))}, {len(segs)} status segment(s).")
        flow = " → ".join(f"{LABEL[sg.state]} {_hm(sg.start)}" + (" (after a gap)" if sg.after_gap else "")
                          for sg in segs[:12])
        parts.append(f"States: {flow}" + (" …" if len(segs) > 12 else "") + ".")
        if st:
            parts.append("Stops: " + "; ".join(_stop_sentence(x, since) for x in st[:6]) + ".")
        if any(sg.state == "emergency" for sg in segs):
            parts.append("Includes an EMERGENCY brake application.")
    out = {
        "generated_at": now_iso(), "timezone": s.archive_timezone, "unit_id": str(unit_id), "detail": detail,
        "window": {"start": _iso(since), "end": _iso(until), "start_local": local_iso(since),
                   "end_local": local_iso(until)},
        "counts": {"packets": len(pk), "segments": len(segs), "stops": len(st)},
        "summary": {"text": " ".join(parts), "stops": [_stop_out(x, since) for x in st]},
        "heard_before": _iso(last_before) if last_before else None,
        "heard_after": _iso(first_after) if first_after else None,
        "coverage": {"components": history_proofs.coverage_intervals(runs, since, until),
                     "how_to_read": "no packets inside an `up` stretch of the EOT receiver means the unit wasn't in "
                                    "range (or wasn't transmitting); inside a gap it means no coverage."},
        "segments" if detail == "segments" else "packets": _clean(page),
    }
    if nxt:
        out["next_cursor"] = encode_cursor({**nxt, "s": _iso(since)})
    return out

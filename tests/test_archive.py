"""Long-term archive (docs/archive.md): durable writes, restarts, retention, the disk guard,
past windows in the API, rail_history and eot_unit_timeline. Against detroitpulse_test."""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from tests.test_api import BOOT, BOTH_TUNED, NEAR, QUIET, QUIET_RAIL, _beats, _mark

T0 = datetime(2026, 12, 17, 23, 0, tzinfo=timezone.utc)     # 18:00 in Detroit


@pytest.fixture()
def spool_dir(tmp_path, monkeypatch):
    from core.settings import reset_settings_cache
    from core.spool import reset_spools
    d = tmp_path / "spool"
    monkeypatch.setenv("SPOOL_DIR", str(d))
    reset_settings_cache()
    reset_spools()
    yield d
    reset_spools()


class _Down:
    """An engine whose connections fail like a stopped Postgres."""
    def begin(self):
        raise sa_exc.OperationalError("SELECT 1", {}, Exception("connection refused"))

    connect = begin


def _count(db, sql: str, **p) -> int:
    with db.connect() as c:
        return int(c.execute(text(sql), p).scalar() or 0)


# ── core/spool.py ───────────────────────────────────────────────────────────

def test_spool_queues_spills_and_replays_without_duplicates(db, spool_dir):
    from core.spool import Spool

    def apply(c, items):
        for it in items:
            c.execute(text("""INSERT INTO pipeline_events (kind, detail) SELECT 'spool_test', CAST(:d AS jsonb)
                              WHERE NOT EXISTS (SELECT 1 FROM pipeline_events WHERE detail->>'k' = :k)"""),
                      {"d": json.dumps(it), "k": it["k"]})
        return len(items)

    sp = Spool("t", apply, memory_max=3, engine=_Down())
    assert sp.submit([{"k": "a"}, {"k": "b"}]) is None          # queued in memory
    assert sp.pending() == 2 and not sp.path.exists()
    assert sp.submit([{"k": "c"}, {"k": "d"}]) is None          # 4 >= 3: spilled to the file
    assert sp.path.read_text().count("\n") == 4
    sp.submit([{"k": "e"}])                                       # behind the file, in memory
    assert sp.replay() is False                                   # still down: memory spilled too
    assert sp.path.read_text().count("\n") == 5
    sp._engine = db                                               # Postgres is back
    assert sp.replay() is True and sp.pending() == 0
    assert sp.path.read_text() == ""
    # a crash between apply and truncate replays the same items: still one row each
    sp._write_lines(sp.path, [{"k": "a"}, {"k": "e"}], "a")
    assert sp.replay() is True
    assert _count(db, "SELECT count(*) FROM pipeline_events WHERE kind = 'spool_test'") == 5
    assert [r for r in sp.status().items() if r[0] == "queued_total"] == [("queued_total", 5)]


def test_a_bad_item_is_set_aside_and_never_blocks_the_rest(db, spool_dir):
    from core.spool import Spool

    def apply(c, items):
        for it in items:
            c.execute(text("INSERT INTO pipeline_events (kind, detail) VALUES (:k, CAST(:d AS jsonb))"),
                      {"k": it["kind"], "d": "{}"})

    sp = Spool("bad", apply, engine=_Down())
    sp.submit([{"kind": "ok1"}, {"kind": "x" * 100}, {"kind": "ok2"}])   # kind is varchar(40)
    sp._engine = db
    assert sp.replay() is True
    assert _count(db, "SELECT count(*) FROM pipeline_events WHERE kind LIKE 'ok%'") == 2
    assert sp.rejected_path.read_text().count("\n") == 1 and sp.rejected_total == 1


# ── ingest: database outages and restarts ───────────────────────────────────

def _csv(path: Path, rows: list[tuple[float, int, int, int]]) -> None:
    """traintap's CSV: (epoch, unit, psi, motion) rows, appended."""
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        if new:
            f.write("timestamp,epoch,source,freq_hz,valid,corrected,unit_addr,pressure_psig,batt_charge_pct,"
                    "batt_cond,message_type,arm_status,motion,marker_light,turbine,valve_ckt,data_block,checkbits_rx\n")
        for ep, unit, psi, motion in rows:
            f.write(f"x,{ep},EOT,457937500,1,0,{unit},{psi},90,OK,0,Normal,{motion},1,0,0,db{ep},0\n")


def test_traintap_restart_mid_ingest_loses_and_duplicates_nothing(db, spool_dir, tmp_path, monkeypatch):
    """Packets read while Postgres is down wait in the spool file; the CSV offset only moves past
    rows that are in the database or the spool. A restart (a new source, same CSV) resumes from
    the saved offset, and re-reading rows that are already in never duplicates them."""
    from core import spool
    from core.settings import reset_settings_cache
    from ingest.sources.traintap import TraintapSource
    csv = tmp_path / "traintap" / "trains.csv"
    monkeypatch.setenv("TRAINTAP_CSV", str(csv))
    reset_settings_cache()
    t = T0.timestamp()
    _csv(csv, [(t + i * 60, 77001, 88, 1) for i in range(5)])
    src = TraintapSource()
    assert src.poll_once() == 5
    sp = src.spools()[0]
    sp._engine = _Down()                                            # Postgres goes away
    _csv(csv, [(t + i * 60, 77001, 70, 0) for i in range(5, 9)])
    assert src.poll_once() == 4 and sp.pending()                     # spooled, durable
    assert src.maybe_beat(force=True) is False                       # no beat while rows wait
    _csv(csv, [(t + i * 60, 77001, 70, 0) for i in range(9, 11)])
    # restart: the process dies with packets still in the spool file and two rows not yet read
    spool.reset_spools()
    src2 = TraintapSource()
    assert src2._offset > 0                                           # resumes from the checkpoint
    src2.spools()[0]._engine = db                                     # Postgres is back
    assert src2.replay_spools() is True
    assert src2.poll_once() == 2
    # a third start with the checkpoint lost re-reads everything: nothing new, nothing doubled
    (spool_dir / "traintap.offset.json").unlink()
    spool.reset_spools()
    assert TraintapSource().poll_once() == 0
    assert _count(db, "SELECT count(*) FROM rail_telemetry") == 11
    assert _count(db, "SELECT count(DISTINCT dedupe_key) FROM rail_telemetry") == 11


def test_sdr_recordings_survive_a_database_outage_and_a_restart(db, spool_dir, tmp_path, monkeypatch):
    from core import spool
    from core.settings import reset_settings_cache
    from ingest.sources.sdr_files import SdrFileSource
    watch = tmp_path / "sdr"
    day = watch / "2026" / "12" / "17"
    day.mkdir(parents=True)
    monkeypatch.setenv("SDR_WATCH_DIR", str(watch))
    reset_settings_cache()
    old = time.time() - 60

    def rec(name):
        p = day / name
        p.write_bytes(b"ID3" + os.urandom(64))
        os.utime(p, (old, old))

    for i in range(3):
        rec(f"csx_road_20261217_2300{i:02d}_160215000.mp3")
    src = SdrFileSource(min_age_s=0)
    src.spools()[0]._engine = _Down()
    assert src.poll_once() == 3                                       # accepted, spooled
    assert _count(db, "SELECT count(*) FROM transcript_chunks") == 0
    spool.spill_all()                                                  # SIGTERM
    spool.reset_spools()
    src2 = SdrFileSource(min_age_s=0)                                  # restart, Postgres back
    assert src2.replay_spools() is True
    rec("csx_road_20261217_230100_160215000.mp3")
    assert src2.poll_once() == 1                                       # the three are duplicates now
    assert _count(db, "SELECT count(*) FROM transcript_chunks") == 4
    assert _count(db, "SELECT count(DISTINCT source_key) FROM transcript_chunks") == 4


def test_a_whisper_result_is_kept_while_the_database_is_down(db, spool_dir):
    from core.workqueue import claim, enqueue_transmission
    from transcribe.worker import TranscriptResult, _store_result, result_spool
    cid = enqueue_transmission(source="sdr_files", source_key="/x/a.mp3", channel_id="csx_road",
                               captured_at=T0, audio_path="/x/a.mp3")
    claim("queued", "transcribing")
    result_spool()._engine = _Down()
    _store_result(cid, TranscriptResult(text="Q999 stalled on the grade", duration_s=2.0, language_probability=1.0,
                                        elapsed_s=0.5, avg_logprob=-0.3), "large-v3-turbo")
    assert result_spool().pending()
    result_spool()._engine = db
    assert result_spool().replay() is True
    with db.connect() as c:
        r = c.execute(text("SELECT status, raw_transcript FROM transcript_chunks WHERE chunk_id = :c"), {"c": cid}).first()
    assert tuple(r) == ("transcribed", "Q999 stalled on the grade")


def test_an_ingest_source_survives_database_errors(spool_dir):
    import threading

    from ingest.sources.base import Source

    class Flaky(Source):
        name = "flaky"
        calls = 0

        def poll_once(self):
            Flaky.calls += 1
            if Flaky.calls < 3:
                raise sa_exc.OperationalError("SELECT 1", {}, Exception("down"))
            stop.set()
            return 0

        def maybe_beat(self, force=False):
            return False

    stop = threading.Event()
    Flaky().run(stop, interval_s=0.01)
    assert Flaky.calls == 3


# ── retention ───────────────────────────────────────────────────────────────

def _chunk(c, ago_days: float, path: str | None = None, status: str = "done", key: str | None = None):
    t = datetime.now(timezone.utc) - timedelta(days=ago_days)
    c.execute(text("""INSERT INTO transcript_chunks (chunk_id, feed_id, channel_id, "timestamp", captured_at, status,
                      source, source_key, audio_path, raw_transcript)
                      VALUES (:id, 'csx_road', 'csx_road', :t, :t, :st, 'sdr_files', :k, :p, 'text')"""),
              {"id": str(uuid.uuid4()), "t": t, "st": status, "k": key or path or str(uuid.uuid4()), "p": path})


def test_nightly_prune_keeps_a_year_of_text_and_two_weeks_of_audio(db, tmp_path, monkeypatch):
    from archive.retention import prune_all
    from core.settings import reset_settings_cache
    watch = tmp_path / "sdr"
    monkeypatch.setenv("SDR_WATCH_DIR", str(watch))
    reset_settings_cache()
    files = {}
    for name, days, status in (("old_done", 20, "done"), ("old_queued", 20, "queued"), ("new_done", 3, "done"),
                               ("ancient", 400, "done")):
        p = watch / f"{name}.mp3"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 1000)
        files[name] = p
        with db.begin() as c:
            _chunk(c, days, str(p.resolve()), status)
    orphan = watch / "disabled_channel.mp3"
    orphan.write_bytes(b"x" * 10)
    t = time.time() - 30 * 86400
    os.utime(orphan, (t, t))
    being_written = watch / "x.mp3.tmp"
    being_written.write_bytes(b"x")
    os.utime(being_written, (t, t))
    with db.begin() as c:
        for table, col in (("rail_telemetry", "ts"), ("receiver_squelch", "at")):
            for days in (400, 300):
                if table == "rail_telemetry":
                    c.execute(text("INSERT INTO rail_telemetry (ts, source, dedupe_key) VALUES (:t, 'EOT', :k)"),
                              {"t": datetime.now(timezone.utc) - timedelta(days=days), "k": f"k{days}"})
                else:
                    c.execute(text("INSERT INTO receiver_squelch (component, at, label, freq_mhz) VALUES "
                                   "('receiver:rail-airband', :t, 'x', 160.2)"),
                              {"t": datetime.now(timezone.utc) - timedelta(days=days)})
        _beats_at = datetime.now(timezone.utc) - timedelta(days=200)
        c.execute(text("INSERT INTO liveness (component, up_since, last_seen) VALUES ('ingest:sdr_files', :a, :a)"),
                  {"a": _beats_at})
    dry = prune_all(dry_run=True)
    assert dry["rows_deleted"]["rail_telemetry"] == 1 and files["old_done"].exists()
    out = prune_all()
    assert out["rows_deleted"]["rail_telemetry"] == 1 and out["rows_deleted"]["receiver_squelch"] == 1
    assert out["rows_deleted"]["transcript_chunks"] == 1                 # only the 400-day-old one
    assert out["rows_deleted"]["liveness"] == 0                          # 200 days: kept for verdicts
    assert not files["old_done"].exists() and files["old_queued"].exists() and files["new_done"].exists()
    assert not orphan.exists() and being_written.exists()
    assert _count(db, "SELECT count(*) FROM transcript_chunks WHERE audio_deleted_at IS NOT NULL") == 1
    assert _count(db, "SELECT count(*) FROM transcript_chunks WHERE raw_transcript = 'text'") == 3   # text kept
    assert _count(db, "SELECT count(*) FROM pipeline_events WHERE kind = 'archive_prune'") == 1


def test_disk_guard_deletes_the_oldest_audio_first(db, tmp_path, monkeypatch):
    from archive import retention
    from core.settings import reset_settings_cache
    watch = tmp_path / "sdr"
    watch.mkdir()
    monkeypatch.setenv("SDR_WATCH_DIR", str(watch))
    reset_settings_cache()
    paths = []
    with db.begin() as c:
        for i, days in enumerate((1, 5, 3, 0.1)):
            p = watch / f"r{i}.mp3"
            p.write_bytes(b"x")
            paths.append((days, p))
            _chunk(c, days, str(p.resolve()))
    free = {"pct": 10.0}

    def fake_free(_path):
        return free["pct"]

    def fake_unlink(self, *a, **k):
        free["pct"] += 3.0                   # each deleted file frees 3 % of the disk
        os.remove(self)

    monkeypatch.setattr(retention, "free_pct", fake_free)
    monkeypatch.setattr(Path, "unlink", fake_unlink)
    monkeypatch.setattr(retention, "AUDIO_BATCH", 1)
    out = retention.disk_guard()
    assert out["action"] == "pruned_audio" and out["free_pct_after"] >= 16
    left = sorted(d for d, p in paths if p.exists())
    assert left == [0.1, 1]                  # the 5- and 3-day-old recordings went first
    assert _count(db, "SELECT count(*) FROM pipeline_events WHERE kind = 'disk_low'") == 1
    free["pct"] = 50.0
    assert retention.disk_guard()["action"] == "none"


def test_the_first_prune_waits_for_the_night():
    from archive.daemon import prune_due
    from core.settings import get_settings
    s = get_settings()
    det = lambda h, m, d=18: datetime(2026, 12, d, h + 5, m, tzinfo=timezone.utc)   # noqa: E731 (EST = UTC-5)
    assert not prune_due(det(14, 0), s, None, started=det(13, 0))     # deployed mid-day: not yet
    assert prune_due(det(3, 20, 19), s, None, started=det(13, 0))     # the next night
    assert prune_due(det(3, 20, 19), s, datetime(2026, 12, 18).date())
    assert not prune_due(det(3, 20, 19), s, datetime(2026, 12, 19).date())
    assert not prune_due(det(3, 0, 19), s, datetime(2026, 12, 18).date())
    assert prune_due(det(9, 0, 19), s, datetime(2026, 12, 17).date())  # a missed night runs at once


def test_growth_report_projects_the_disk(db, tmp_path, monkeypatch):
    from archive.report import build, render
    from core.settings import reset_settings_cache
    monkeypatch.setenv("SDR_WATCH_DIR", str(tmp_path))
    reset_settings_cache()
    with db.begin() as c:
        for d in range(1, 15):
            _chunk(c, d)
    r = build(days=14)
    k = next(x for x in r["database"]["kinds"] if x["table"] == "transcript_chunks")
    assert k["rows_per_day"] == pytest.approx(1.0, abs=0.15)
    assert "levels off" in render(r) and r["projection"]["steady_state_bytes"] > 0


# ── time windows ────────────────────────────────────────────────────────────

def test_times_without_an_offset_are_detroit_local():
    from core.timeutil import WindowError, parse_time, resolve_window
    assert parse_time("2026-12-17T20:41") == datetime(2026, 12, 18, 1, 41, tzinfo=timezone.utc)
    assert parse_time("2026-07-04T12:00") == datetime(2026, 7, 4, 16, 0, tzinfo=timezone.utc)      # EDT
    assert parse_time("2026-12-17") == datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc)
    assert parse_time("2026-12-17T20:41:00Z") == datetime(2026, 12, 17, 20, 41, tzinfo=timezone.utc)
    now = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
    w = resolve_window("2026-12-17T18:00", "2026-12-17T23:00", 30, now)
    assert w.historical and w.minutes(now) == 300
    assert not resolve_window(None, None, 30, now).historical
    assert not resolve_window("2026-12-18T17:00", "2026-12-20", 30, now).historical    # end in the future: now
    with pytest.raises(WindowError):
        resolve_window("2026-12-17T23:00", "2026-12-17T18:00", 30, now)
    with pytest.raises(WindowError):
        resolve_window(None, None, 400 * 1440, now)
    with pytest.raises(WindowError):
        parse_time("last tuesday")


# ── EOT segments ────────────────────────────────────────────────────────────

def test_packets_collapse_into_states_with_stops_and_starts():
    from rail.timeline import Packet, segments, stops
    m = lambda mins, status, psi, motion: Packet(T0 + timedelta(minutes=mins), 77001, "EOT", status, False,  # noqa: E731
                                                 psi, motion)
    pk = [m(0, "moving", 86, True), m(1, "moving", 86, True), m(2, "stopped_released", 80, False),
          m(5, "stopped_service", 60, False), m(14, "stopped_service", 59, False), m(15, "moving", 80, True),
          m(80, "moving", 85, True)]                      # a 65-minute silence before the last packet
    segs = segments(pk)
    assert [s.state for s in segs] == ["moving", "stopped_brakes_released", "stopped_brakes_applied", "moving",
                                       "moving"]
    assert segs[2].packets == 2 and segs[2].psi_min == 59 and segs[-1].after_gap
    st = stops(segs)
    assert len(st) == 1 and st[0].start == T0 + timedelta(minutes=2) and st[0].moved_at == T0 + timedelta(minutes=15)
    assert st[0].states == ["stopped_brakes_released", "stopped_brakes_applied"]


# ── the API over past windows ───────────────────────────────────────────────

def _hist_client(cfg_dir, tmp_path, monkeypatch):
    from core import config_files
    from core.settings import reset_settings_cache
    (cfg_dir / "channels.local.yaml").write_text(yaml.safe_dump(QUIET))
    (cfg_dir / "rail_channels.local.yaml").write_text(yaml.safe_dump(QUIET_RAIL))
    config_files.clear_cache()
    status = tmp_path / "receivers"
    status.mkdir()
    for name in ("rail-airband", "traintap-eot"):
        _mark(status, name)
    monkeypatch.setenv("RECEIVER_STATUS_DIR", str(status))
    reset_settings_cache()
    from api.main import create_app
    return TestClient(create_app())


SQUELCH_DETAIL = {"counters": {'channel_squelch_counter{freq="160.215",label="csx_road"}': 4,
                               'channel_squelch_counter{freq="160.950",label="csx_yard"}': 1}}


def _run(db, component, start, end, fingerprint="", detail=None):
    with db.begin() as c:
        c.execute(text("""INSERT INTO liveness (component, up_since, last_seen, fingerprint, detail)
                          VALUES (:c, :a, :b, :f, CAST(:d AS jsonb))"""),
                  {"c": component, "a": start, "b": end, "f": fingerprint, "d": json.dumps(detail or {})})


def _history_runs(db, start, end, receiver_gap=None):
    from core.liveness import pairs_fingerprint
    from core.receivers import parse_airband_pairs
    pairs = parse_airband_pairs(BOTH_TUNED)
    det = {"pairs": [list(p) for p in pairs], "started": BOOT, **SQUELCH_DETAIL}
    if receiver_gap:
        _run(db, "receiver:rail-airband", start, receiver_gap[0], pairs_fingerprint(pairs), det)
        _run(db, "receiver:rail-airband", receiver_gap[1], end, pairs_fingerprint(pairs),
             {**det, "started": "boot-2"})
    else:
        _run(db, "receiver:rail-airband", start, end, pairs_fingerprint(pairs), det)
    _run(db, "receiver:traintap-eot", start, end, "", {"started": BOOT})
    _run(db, "ingest:sdr_files", start, end)
    _run(db, "ingest:traintap", start, end)


def test_a_past_window_is_judged_from_the_archived_history(db, cfg_dir, tmp_path, monkeypatch):
    """Yesterday evening, with receivers and ingest up the whole time and nothing heard: quiet,
    from the history alone (the receivers' files now say nothing about then). A receiver restart
    in the window: can't confirm. No history at all: not covered."""
    client = _hist_client(cfg_dir, tmp_path, monkeypatch)
    _history_runs(db, T0 - timedelta(hours=2), T0 + timedelta(hours=8))
    q = {**NEAR, "start": "2026-12-17T19:00", "end": "2026-12-17T21:00"}
    a = client.get("/v1/rail/activity", params=q).json()
    assert a["historical"] is True and a["window"]["start_local"] == "2026-12-17T19:00:00-05:00"
    assert {k: v["state"] for k, v in a["verdicts"].items()} == {"rail_voice": "quiet", "eot": "quiet"}
    assert a["verdicts"]["rail_voice"]["window_end"] == "2026-12-18T02:00:00Z"
    assert "was quiet" in a["coverage"]["note"]
    with db.begin() as c:
        c.execute(text("DELETE FROM liveness"))
    _history_runs(db, T0 - timedelta(hours=2), T0 + timedelta(hours=8),
                  receiver_gap=(T0 + timedelta(hours=1, minutes=10), T0 + timedelta(hours=1, minutes=11)))
    a = client.get("/v1/rail/activity", params=q).json()
    v = a["verdicts"]["rail_voice"]
    assert v["state"] == "unknown" and any("listening only" in r for r in v["reasons"])
    assert a["verdicts"]["eot"]["state"] == "quiet"
    with db.begin() as c:
        c.execute(text("DELETE FROM liveness"))
    a = client.get("/v1/rail/activity", params=q).json()
    assert {k: v["state"] for k, v in a["verdicts"].items()} == {"rail_voice": "not_covered", "eot": "not_covered"}
    assert "no coverage" in a["coverage"]["note"]


def _seed_night(db):
    """A past evening: transcripts on csx_road, one EOT unit stopping for an hour."""
    with db.begin() as c:
        for i, (mins, tx) in enumerate(((75, "Q999 north main approach at the test signal"),
                                        (101, "Q999 stalled on the grade"), (155, "we didn't clear the crossing"))):
            c.execute(text("""INSERT INTO transcript_chunks (chunk_id, feed_id, channel_id, "timestamp", captured_at,
                              status, raw_transcript, source, source_key) VALUES (gen_random_uuid(), 'csx_road',
                              'csx_road', :t, :t, 'done', :tx, 'sdr_files', :k)"""),
                      {"t": T0 + timedelta(minutes=mins), "tx": tx, "k": f"n{i}"})
        for i in range(0, 200, 2):
            stopped = 85 <= i < 160
            c.execute(text("""INSERT INTO rail_telemetry (ts, channel, source, unit_id, brake_pipe_psig, motion, status,
                              emergency, dedupe_key) VALUES (:t, 'eot_hot', 'EOT', 77001, :p, :m, :s, false, :k)"""),
                      {"t": T0 + timedelta(minutes=i), "p": 62 if stopped else 85, "m": not stopped,
                       "s": "stopped_service" if stopped else "moving", "k": f"p{i}"})


def test_rail_history_merges_the_evening_in_time_order(db, cfg_dir, tmp_path, monkeypatch):
    client = _hist_client(cfg_dir, tmp_path, monkeypatch)
    _history_runs(db, T0 - timedelta(hours=2), T0 + timedelta(hours=8))
    _seed_night(db)
    q = {"subdivision": "TESTNAME", "start": "2026-12-17T19:00", "end": "2026-12-17T22:00"}
    h = client.get("/v1/rail/history", params=q).json()
    assert h["place"]["subdivision"] == "Test Sub" and h["historical"] is True
    kinds = [(e["ts_local"][11:16], e["kind"], e.get("state")) for e in h["events"]]
    assert kinds == [("19:00", "eot_status", "moving"), ("19:15", "transcript", None),
                     ("19:26", "eot_status", "stopped_brakes_applied"), ("19:41", "transcript", None),
                     ("20:35", "transcript", None), ("20:40", "eot_status", "moving")]
    assert h["events"][0]["began_before_window"] is True and h["events"][0]["first_heard_local"][11:16] == "18:46"
    assert h["events"][1]["text_untrusted"].startswith("Q999 north main")
    stop = h["summary"]["stops"][0]
    assert stop["stopped_at_local"].startswith("2026-12-17T19:26") and stop["moved_at_local"].startswith("2026-12-17T20:40")
    assert "unit 77001 stopped at 19:26" in h["summary"]["text"] and "moved again at 20:40 (1 h 14 min)" in h["summary"]["text"]
    assert h["verdicts"]["rail_voice"]["state"] == "activity"
    comps = {x["component"]: x for x in h["coverage"]["components"]}
    assert comps["receiver:rail-airband"]["covered_pct"] == 100.0 and comps["receiver:rail-airband"]["gaps"] == []
    # paging: three pages of two, same events, no repeats
    seen, cur = [], None
    while True:
        r = client.get("/v1/rail/history", params={**q, "limit": 2, **({"cursor": cur} if cur else {})}).json()
        seen += [(e["ts"], e["kind"]) for e in r["events"]]
        cur = r.get("next_cursor")
        if not cur:
            break
    assert seen == [(e["ts"], e["kind"]) for e in h["events"]]
    # a gap in the receiver's history shows as a gap
    with db.begin() as c:
        c.execute(text("DELETE FROM liveness WHERE component = 'receiver:rail-airband'"))
    h = client.get("/v1/rail/history", params=q).json()
    g = {x["component"]: x for x in h["coverage"]["components"]}.get("receiver:rail-airband")
    assert g is None or g["covered_pct"] == 0
    r = client.get("/v1/rail/history", params={"subdivision": "Nowhere Sub"})
    assert r.status_code == 400 and "known: CSX Test Sub" in r.json()["error"]["message"]


def test_eot_unit_timeline_collapses_packets_into_states(db, cfg_dir, tmp_path, monkeypatch):
    client = _hist_client(cfg_dir, tmp_path, monkeypatch)
    _seed_night(db)
    j = client.get("/v1/rail/eot/77001/timeline", params={"start": "2026-12-17T18:00", "end": "2026-12-18T00:00"}).json()
    assert [s["state"] for s in j["segments"]] == ["moving", "stopped_brakes_applied", "moving"]
    assert j["counts"] == {"packets": 100, "segments": 3, "stops": 1}
    assert j["segments"][1]["brake_pipe_psi"]["min"] == 62
    p = client.get("/v1/rail/eot/77001/timeline", params={"start": "2026-12-17T18:00", "end": "2026-12-18T00:00",
                                                         "detail": "packets", "limit": 60}).json()
    assert len(p["packets"]) == 60 and p["next_cursor"]
    p2 = client.get("/v1/rail/eot/77001/timeline", params={"start": "2026-12-17T18:00", "end": "2026-12-18T00:00",
                                                          "detail": "packets", "limit": 60,
                                                          "cursor": p["next_cursor"]}).json()
    assert len(p2["packets"]) == 40 and "next_cursor" not in p2
    none = client.get("/v1/rail/eot/1/timeline", params={"start": "2026-12-17T18:00", "end": "2026-12-18T00:00"}).json()
    assert none["counts"]["packets"] == 0 and "No packets from unit 1" in none["summary"]["text"]


def test_search_reaches_any_archived_window_and_pages(db, cfg_dir, tmp_path, monkeypatch):
    client = _hist_client(cfg_dir, tmp_path, monkeypatch)
    _seed_night(db)
    r = client.get("/v1/transcripts/search", params={"q": "Q999", "start": "2026-12-17", "end": "2026-12-18T12:00",
                                                     "limit": 1}).json()
    assert [x["text_untrusted"] for x in r["results"]] == ["Q999 stalled on the grade"] and r["next_cursor"]
    r2 = client.get("/v1/transcripts/search", params={"q": "Q999", "start": "2026-12-17", "end": "2026-12-18T12:00",
                                                      "limit": 1, "cursor": r["next_cursor"]}).json()
    assert [x["text_untrusted"][:9] for x in r2["results"]] == ["Q999 nort"] and "next_cursor" not in r2
    # the default (last 60 minutes) still finds nothing from last night, as before
    assert client.get("/v1/transcripts/search", params={"q": "Q999"}).json()["results"] == []
    assert client.get("/v1/transcripts/search", params={"q": "Q999", "cursor": "garbage"}).status_code == 400


def test_rail_activity_pages_cut_every_list_at_one_time(db, cfg_dir, tmp_path, monkeypatch):
    client = _hist_client(cfg_dir, tmp_path, monkeypatch)
    _seed_night(db)
    q = {**NEAR, "start": "2026-12-17T18:00", "end": "2026-12-18T00:00", "limit": 30}
    got = {"transcripts": [], "eot_hot": []}
    cur, pages = None, 0
    while True:
        a = client.get("/v1/rail/activity", params={**q, **({"cursor": cur} if cur else {})}).json()
        pages += 1
        for k in got:
            got[k] += [x["ts"] for x in a[k]]
            assert len(a[k]) <= 30
        cur = a.get("next_cursor")
        if not cur:
            break
        oldest_eot = min(x["ts"] for x in a["eot_hot"])
        assert all(x["ts"] >= oldest_eot for x in a["transcripts"])     # one span per page
    assert pages == 4 and len(got["eot_hot"]) == 100 and len(set(got["eot_hot"])) == 100
    assert len(got["transcripts"]) == 3
    assert a["verdicts"]["eot"]["counts"]["eot_packets"] == 100           # verdicts: the whole window

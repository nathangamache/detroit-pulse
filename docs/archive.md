# Long-term archive

Pulse keeps radio and rail data for the long term, so a past night (a stalled train blocking a
crossing, say) can still be looked at weeks later: transcripts, recordings, EOT/HOT packets,
defect-detector readouts, reason labels, incidents, and the receiver/ingest heartbeat history
that tells "quiet" from "no coverage" for a past window.

## 1. How it worked before (survey, 2026-12-18)

Surveyed on the production host before anything was changed.

### Where each kind of data lives

Everything is in the one Postgres (PostGIS 16) database Pulse already uses: container
`pulse-postgis`, volume `detroit-pulse_pulse_pgdata`, database `detroitpulse`. There are no
other stores, except the receivers' own output files, which are the ingest stage's input.

| Data | Where | Notes |
|---|---|---|
| Transcripts | `transcript_chunks` (`raw_transcript`, `captured_at`, `channel_id`/`feed_id`, `asr_avg_logprob`) | one row per transmission, inserted at ingest (status `queued`) and updated by Whisper. `tsv` is a generated tsvector with a GIN index |
| Recordings without text | the same table: `status` queued/transcribing/error, or `done` with an empty transcript (`prefilter = 'empty'`) | never dropped: an empty transcript is stored as a finished non-incident |
| Reason labels | `transcript_chunks.rail->>'reason_label'` (extraction result); `/v1/rail/activity` maps them to contract labels when it answers | not stored separately |
| EOT/HOT packets | `rail_telemetry` (unit_id, brake_pipe_psig, motion, status, emergency, ts, raw jsonb), unique `dedupe_key` = epoch:source:unit:data_block | from traintap's CSV |
| Defect-detector readouts | `rail_detector_events` | parsed by pulse-extract |
| Scanner incidents | `incidents` (+ chunks linked by `incident_id`) | |
| Coverage / verdict data | `liveness` (unbroken heartbeat runs per receiver and ingest source), `receiver_squelch` (squelch openings per stats sample) | what proves a window quiet |
| Audio | volume `pulse_sdr`: `/data/sdr/YYYY/MM/DD/<channel>_<UTC time>_<freq>.mp3`, written by rail-airband (uid 10020, day folders mode 755) | `transcript_chunks.audio_path` points at the file |
| traintap raw output | volume `pulse_traintap`: `trains.csv` (every packet since 2026-11-29, never rotated), `passes.csv`, `signal.csv` | Pulse re-reads `trains.csv` from the top at every start, deduplicated by `dedupe_key` |
| Receiver heartbeats | volume `pulse_receivers`: `rail-airband.prom`, `traintap-eot.heartbeat`, `*.started` | overwritten in place, no history: the history is `liveness` |

### What deleted or aged out data

- **`liveness` and `receiver_squelch`: pruned after 3 days** (`LIVENESS_KEEP_DAYS=3`, in
  `core/liveness.py record_ingest`, hourly). This is the only real loss: after 3 days Pulse can
  no longer tell a quiet past window from one with no coverage.
- `geocode_cache`: hits expire after 30 days, misses after 24 h (by design).
- Nothing deletes transcripts, recordings without text, EOT/HOT packets, detector readouts or
  incidents. There are no cron jobs, TTLs or systemd timers for Pulse. Audio is never deleted:
  `SDR_DELETE_AFTER_TRANSCRIBE` defaults to false, and wouldn't work in the container stack
  anyway, because pulse-transcribe (uid 10010) can't write rail-airband's day folders (755, uid
  10020). Its `os.remove` fails without a word.
- Ring buffers kept in memory: only working state. These are the transcriber's prompt context
  per channel (5 min), sdr_files' set of seen paths, traintap's last reading per unit (rebuilt
  from the database), and Redis `pulse:debug-history` (debug UI only). Redis carries doorbells
  and pub/sub, not data.
- Container logs: json-file, 10 MB × 5 per container. They hold no data that isn't in Postgres.

### Were the 720 and 1440 minute caps only input limits?

Yes. The data was still there. The caps were validation only, in two places:
- Pulse: `/v1/rail/activity` rejected `since_minutes > 720`; `/v1/transcripts/search` and
  `/v1/incidents/near` rejected anything over 1440.
- Gateway (godseye-detroit-connector `src/pulse/tools.ts`): the same maxima in the tools'
  input schemas.

Both windows were also relative to "now", so a past evening could only be reached while it was
still inside the last 12 h (rail) or 24 h (transcripts). On 2026-12-18 the database still held
every transcript and EOT packet of the previous evening's stalled train. Its coverage history
would have been pruned two days later.

The lists in `/v1/rail/activity` were also capped at the newest 100 rows each, with no paging.

Gaps in how writes survive (no data was lost this way, but it could be):
- The ingest sources and the transcribe loop had no error handling around database calls. One
  failed query (Postgres restarting) ended the thread for good until the container restarted
  (`run_pipeline.py` only logs "stage threads not alive").
- traintap moved its CSV offset forward *before* inserting, so packets from a failed insert
  were skipped until the next restart re-read the whole file.
- A Whisper result whose `UPDATE` failed was thrown away. The row went back to the queue after
  15 minutes and was transcribed again.

### Disk and growth (2026-11-29 to 2026-12-18, 20 days)

- Disk: `/` (which also holds `/var/lib/docker`) is 901 GB, 514 GB free (57 %).
- Database: 80 MB total (transcript_chunks 35 MB for 38,985 rows, rail_telemetry 22 MB for
  23,650 rows, receiver_squelch 1.9 MB for 3 days). That works out to about 3.5 MB a day.
- Transcripts: about 1,900 recordings a day (1,150 to 4,370), about 230 of them with speech.
- EOT/HOT: about 1,200 packets a day (230 to 2,700) from 10 to 18 units.
- Audio: 404 MB for 38,988 files, about 20 MB a day.
- traintap CSVs: 4.6 MB in total.

## 2. What is kept now, and for how long

The archive is the same Postgres database (it fits: PostGIS, already holds everything, and is
backed by a named volume), so there is no second store to keep in sync.

| Kept | For | Setting |
|---|---|---|
| Transcripts (timestamp, channel/feed_id, `asr_avg_logprob` confidence, reason label in `rail`), recordings without text, EOT/HOT packets, detector readouts, incidents | 365 days | `ARCHIVE_TEXT_RETENTION_DAYS` |
| Coverage history: `liveness` runs and `receiver_squelch` samples, which tell quiet from no coverage for past windows | 365 days (was 3) | the same |
| `pipeline_events`, `llm_usage` | 365 days | the same |
| Audio recordings (files) | 14 days; the row and transcript stay, `audio_deleted_at` is set | `ARCHIVE_AUDIO_RETENTION_DAYS` |

Retention settings live in `core/settings.py` (`.env.example`) and `deploy/docker-compose.yml`
(`x-pulse-env`, overridable from `deploy/.env`). Where you live (`where_am_i`) is not part of
Pulse and is still never stored as history.

## 3. How it works

**Durable writes** (`core/spool.py`). The three writes the ingest stage makes (a new recording,
an EOT/HOT packet, a Whisper result) go through a spool per kind. If Postgres is down or too
busy, they wait in memory (up to `SPOOL_MEMORY_MAX`), then in `/data/spool/<kind>.jsonl` (volume
`pulse_spool`, fsynced). A replayer thread puts them in the database when it answers again.
Every write is idempotent: recordings `ON CONFLICT` on `source_key`/`chunk_id`, packets on
`dedupe_key` (packet time + source + unit + data block), and results with an `UPDATE` that only
touches a row still waiting for its transcript. So replays and restarts never duplicate. traintap
saves its CSV offset (`traintap.offset.json`) only after the packets before it are in the
database or the spool file. sdr_files' audio files stay on disk until they are in. The ingest
sources and the transcribe loop now retry after any error instead of ending the thread. While a
source has rows waiting, it doesn't beat, so an outage is a gap in the liveness history, and its
window reads "can't confirm", never quiet.

**Nightly prune and disk guard** (`archive/`, container `pulse-archive`, uid 10020 like
rail-airband, so it can delete in rtl_airband's 755 day folders). It runs the prune once a day at
`ARCHIVE_PRUNE_AT` (03:17 America/Detroit). The first prune waits for that time, and a night
missed while the job was down runs at the next check. Text is deleted in batches; audio only
for finished rows (done/error), oldest first. Files no row claims (a disabled channel's) go a
week after the audio retention. Every 10 minutes (`DISK_GUARD_INTERVAL_S`) it checks free space
on the audio volume's filesystem. Below `DISK_GUARD_MIN_FREE_PCT` (15 %) it warns, records
`disk_low` in `pipeline_events`, and deletes the oldest finished recordings until it is 1 point
above. Text is never deleted for space.

    docker exec pulse-archive python -m archive report      # growth per day, disk projection
    docker exec pulse-archive python -m archive prune --dry-run
    docker exec pulse-archive python -m archive guard

**Indexes** (migration `f3a9c2d4e6b8`): time on every table, including the expression
`coalesce(captured_at, "timestamp")` the API filters on (the old `captured_at` index couldn't
serve it); channel/feed per time; detector `lower(subdivision)` per time; EOT `(source,
unit_id, ts)`; liveness `(component, last_seen)`. Full-text: the existing tsvector GIN, plus a
trigram GIN on `raw_transcript` for the substring match.

**API** (docs/pulse-api.md, "Past windows"): `start`/`end` (local America/Detroit unless an
offset is given) and paging on `/v1/rail/activity` and `/v1/transcripts/search`, with lookbacks
up to the retention. Defaults and output are unchanged when the new parameters aren't used.
Past windows get verdicts from the archived history (`api/history_proofs.py`). New endpoints:
`/v1/rail/history` (one timeline for a time range and a place or subdivision: transcripts,
EOT/HOT status changes and detector readouts in order, stops and starts, verdicts, receiver
up/gap intervals) and `/v1/rail/eot/{unit_id}/timeline` (one unit's packets collapsed into
moving / stopped, brakes released / stopped, brakes applied / emergency). The gateway's MCP
tools `rail_activity_near`, `search_transcripts`, `rail_history` and `eot_unit_timeline` expose
them, with radio text still marked untrusted.

**Not done:** nightly backups to another machine (deferred by choice, 2026-12-18). The archive
is on the host's one disk only.

## 4. Checked on 2026-12-18 (after deploying)

- **Restart mid-ingest.** pulse-transcribe was killed with SIGKILL and left down for 75 s while
  the receivers ran, then started: traintap resumed from its saved offset. Postgres was
  stopped for 2.5 minutes mid-ingest: the 2 packets that arrived waited in `telemetry.jsonl`
  and were replayed seconds after it came back, and every stage kept running. After each test,
  every finished recording on disk had exactly one row (39,140 = 39,140), every valid CSV
  packet had exactly one row (23,739 = 23,739), and there were 0 duplicate keys. No voice
  transmission happened to arrive during the outage itself; the test suite covers that path
  (tests/test_archive.py).
- **Growth** (14 full days, 2026-12-04 to 12-17): text and telemetry 4.2 MB a day (about 2,340
  recordings and 1,330 EOT packets), audio 21.2 MB a day. At the defaults Pulse levels off near
  1.8 GB (a year of text 1.5 GB, two weeks of audio 0.3 GB). It holds 0.44 GB now, and the disk
  has 550 GB free (57 %, guard at 145 GB), so the disk lasts indefinitely for Pulse. Without the
  audio prune, audio alone would take about 7.7 GB a year. The first prune (2026-12-19 03:17)
  deletes 6,207 recordings older than Dec 5 (45 MB) and no text.
- **rail_history** for a past evening (2026-12-17 19:30 to 23:00) on the home subdivision: 148
  transmissions and 363 EOT packets from 5 units, with the stalled train's EOT stop (1 h 15 min,
  brakes applied, then moving again) and the crew's radio calls about it, in order. The
  receivers and ingest were up for the whole window.

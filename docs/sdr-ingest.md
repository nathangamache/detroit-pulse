# SDR ingest: rtl_airband and traintap into Pulse

Pulse's audio comes from your own receivers. No hardware is attached yet; everything
below is built and tested against fixtures, and goes live by pointing the SDR software at
the directories Pulse watches. Until then `/v1/feeds/status` reports every feed's receiver
as `not_installed` ([6](#6-receiver-heartbeats), [7](#7-from-not_installed-to-listening)).

```
RTL-SDR #1 ── rtl_airband (multichannel NFM, split_on_transmission) ──▶ data/sdr/…/<template>_<time>.mp3
           ├─ stats file every 15 s ─────────────────────────────────▶ data/receivers/rail-airband.prom
           └─ start marker, written before every start ──────────────▶ data/receivers/rail-airband.started
RTL-SDR #2 ── traintap (EOT 457.9375 / HOT 452.9375 MHz) ──────────────▶ data/traintap/trains.csv
           ├─ heartbeat every ~60 s ─────────────────────────────────▶ data/receivers/traintap-eot.heartbeat
           └─ start marker, written before every start ──────────────▶ data/receivers/traintap-eot.started
                                                                              │
                     INGEST_SOURCES=sdr_files,traintap  (run_pipeline.py --stages ingest)
                     /v1/feeds/status reads data/receivers (RECEIVER_STATUS_DIR)
                     the ingest stage records its own heartbeat and the receivers' in
                     Postgres `liveness`, which /v1/rail/activity `verdicts` need (8)
```

## 1. Voice channels with rtl_airband

[RTLSDR-Airband](https://github.com/rtl-airband/RTLSDR-Airband) demodulates many
narrowband FM channels inside one dongle's ~2.4 MHz and, with `split_on_transmission`,
writes **one file per transmission**. That is exactly what Pulse wants: no chunking, no
VAD cut points, capture time in the filename.

Example `rtl_airband.conf` (one dongle covering two channels in the 160-161 MHz railroad
pool; frequencies are placeholders, use your own plan):

```
devices: ({
  type = "rtlsdr"; index = 0; gain = 30; centerfreq = 160.8; correction = 0;
  mode = "multichannel";
  channels: (
    { freq = 160.215; modulation = "nfm";
      outputs: ({ type = "file"; directory = "/home/<you>/projects/godseye/detroit-pulse/data/sdr";
                  filename_template = "rail_road"; split_on_transmission = true;
                  dated_subdirectories = true; }); },
    { freq = 161.250; modulation = "nfm";
      outputs: ({ type = "file"; directory = "/home/<you>/projects/godseye/detroit-pulse/data/sdr";
                  filename_template = "rail_dispatcher"; split_on_transmission = true; }); }
  );
});
```

What Pulse relies on (checked against RTLSDR-Airband `src/output.cpp`, master 2026-11-02):

* File name: `<filename_template>[_<tx start>]_<file open>[_<freq Hz>].mp3`, timestamps
  `%Y%m%d_%H%M%S` **in UTC** unless the global `localtime = true` (then set
  `SDR_FILENAME_TZ=America/Detroit`).
* The second and later parts of a transmission longer than `split_max_file_time` carry
  the transmission start first (with `split_include_transmission_start = true`); Pulse
  ingests each part as its own transmission.
* `_<freq Hz>` appears only with `include_freq = true`. Use it in **scan** mode, where
  one output covers several frequencies; Pulse then maps the file by frequency.
* While recording the file is `<name>.mp3.tmp`; Pulse ignores `.tmp` and also waits
  until a file hasn't changed for `SDR_MIN_FILE_AGE_S` (1.5 s).
* `rawfile` outputs (`.cf32` I/Q) are ignored.

Map templates to channels in `config/channels.local.yaml` (gitignored; copy the
structure from `config/channels.yaml`):

```yaml
channels:
  - id: csx_example_road          # stable id used in the API and database
    label: CSX <Sub> road channel
    kind: rail_road               # police|fire|ems|public_safety|rail_road|rail_dispatcher|rail_yard|
                                  # rail_detector|rail_voice (use not confirmed yet)|eot
    templates: [rail_road]        # rtl_airband filename_template(s)
    freq_mhz: 160.215             # also used to match include_freq files
    railroad: CSX
    subdivision: <Sub>
    county: Wayne
    receiver: rail-airband        # optional; the default for rail_* voice kinds (eot: traintap-eot)
    coverage:                     # optional; what /v1/feeds/status reports this channel hears
      area: <area name>
      radius_km: 5
      lines:
        - railroad: CSX
          name: <Sub>                     # as one dataset names it (e.g. FRA's crossing inventory)
          aliases: ["<OTHER NAME (CSXT)>"]  # every other name of the same track (e.g. NARN's)
    vocab: [<public station or CP names along the line>]
```

Use `kind: rail_voice` for a licensed frequency whose use (road, dispatcher, yard) you
haven't confirmed on air yet: it is recorded, transcribed and treated as rail like the
others, and reported as `road` in `/v1/rail/activity`. Change it once you've listened.

Files whose template matches nothing are still ingested as `unmapped:<template>` (with a
warning) so nothing is lost; they show up in `/v1/feeds/status` with `"unmapped": true`.

**Public-safety caveat.** Much of Wayne/Oakland/Washtenaw police and fire dispatch runs
on P25 trunked systems (MPSCS and others), which rtl_airband cannot decode. For those,
use [trunk-recorder](https://github.com/robotastic/trunk-recorder) writing call files into
the same directory: Pulse reads its `<talkgroup>-<epoch>_<freq>.wav|m4a` names and the
`.json` sidecar (talkgroup, freq, start_time) and maps talkgroups via `talkgroups:` in
`channels.local.yaml`. This path is parsed and unit-tested but not yet run against real
trunk-recorder output.

Transcription settings live in `.env` (`WHISPER_MODEL=small.en`, `int8`, 8 threads).
PyAV decodes mp3/m4a/wav in-process; no ffmpeg binary is needed. Set
`SDR_DELETE_AFTER_TRANSCRIBE=true` if you don't want to keep the recordings.

## 2. EOT/HOT telemetry with traintap

[traintap](https://github.com/trickv/traintap) decodes AAR S-9152 EOT/HOT/DPU packets
natively from I/Q. Run it on a second dongle (one dongle can't cover both 457.9375 and
452.9375 MHz at once):

```
traintap --csv /home/<you>/projects/godseye/detroit-pulse/data/traintap/trains.csv --mode eot
```

(or its Docker image with `./data/traintap` mounted at `/data`). It appends one row per
BCH-valid packet (`timestamp, epoch, source, freq_hz, valid, corrected, unit_addr,
pressure_psig, batt_charge_pct, batt_cond, message_type, arm_status, motion,
marker_light, turbine, valve_ckt, data_block, checkbits_rx`) and touches `heartbeat`
next to the CSV every minute (or the file given with `--heartbeat`; the container stack uses
`--heartbeat /status/traintap-eot.heartbeat`, see [6](#6-receiver-heartbeats)).

Pulse's `traintap` source (`TRAINTAP_CSV`) tails that file by byte offset (half-written
lines wait; traintap's header-change rotation to `trains.csv.N` is followed), stores each
packet once in `rail_telemetry`, and interprets it with `rail/eot.py`:

| reading | status |
|---|---|
| moving, pipe >= 75 psig | `moving` |
| moving, pipe 16-74 | `moving_braking` |
| stopped, >= 75 | `stopped_released` |
| stopped, 45-74 | `stopped_service` (normal stop) |
| stopped, 16-44 | `stopped_heavy` |
| <= 15 psig while moving, or after the same unit read >= 60 within 10 min | `emergency_*`, `emergency = true` |
| <= 15 psig with no recent charge | `no_air` (a cold EOT, not an emergency) |

HOT command semantics are provisional in traintap, so HOT packets are flagged as
emergencies only for message types listed in `rail.eot.HOT_EMERGENCY_MESSAGE_TYPES`
(empty until real captures confirm the code). Give the eot channel a `bias:` point at the
receiver and a `coverage.radius_km` for what it really hears (or an `area_id`):
`/v1/rail/activity` attributes its telemetry only to points inside that circle, and to no
point at all without one ([pulse-api.md](pulse-api.md#rail_activity_near), item 2).

## 3. Rail channel plan

`config/rail_channels.local.yaml` says which channels cover which subdivision (and where
that subdivision is), which is how `/v1/rail/activity` decides coverage. Start from FCC
ULS public data:

```
curl -O https://data.fcc.gov/download/pub/uls/complete/l_LMpriv.zip && unzip l_LMpriv.zip -d l_LMpriv
uv run python scripts/import_fcc_uls.py --uls-dir l_LMpriv
```

It keeps active CSX, CN/Grand Trunk, Norfolk Southern, Conrail Shared Assets and Amtrak
licenses at fixed sites inside the coverage bbox, with frequencies in the 160.110-161.565
MHz pool and computed AAR channel numbers. Every entry is `verified: false` with its FCC
call sign as `source`. ULS has no subdivision field, so entries are grouped per county;
move them to real subdivisions, set `use` (road/dispatcher/yard/detector, or `unknown`
until confirmed) and `channel_id`, and mark `verified: true` only after you've heard them.
Do not use RadioReference data.

Give a subdivision `aliases:` when other datasets name the track differently (FRA's
crossing inventory and NARN don't always agree): the gateway passes NARN's name as the
`subdivision` hint, and Pulse matches it exactly (once normalised) against names and aliases.
The hint only picks among lines whose `center` + `radius_km` (or `bbox`) contains the point:
give every subdivision one, sized to what its receiver really hears, or no point counts as
covered by it.

## 4. Defect detectors

Detector voices usually transmit on the road channel. The prefilter recognises readouts
(`rail/detector.py`), parses milepost, track, direction, axles, speed, temperature and
the result (no defects / alarm types / integrity failure), and stores a
`rail_detector_events` row without calling Claude. Readouts the rules can't complete go
to the batch call, whose `rail.detector` fills the gaps (`parse_source = llm`).

## 5. Testing without hardware

* `tests/test_ingest.py` builds rtl_airband-style trees (dated subdirectories, `.tmp`
  files, scan-mode frequencies, unmapped templates) and traintap CSVs.
* `tests/test_receivers.py` covers heartbeats, receiver states, coverage and
  `coverage_summary` without a database; `tests/test_api.py` checks "no receiver" vs "quiet"
  end to end; `tests/test_verdicts.py` checks each rule of the `verdicts` proof (coverage
  radius, listening for the whole window, restarts only the start markers show, frequency,
  ingest heartbeat, squelch openings that never became recordings, nothing heard),
  `tests/test_liveness.py` the heartbeat history itself, and `tests/test_deploy.py` that both
  entrypoints write the start marker before the receiver starts.
* `INGEST_SOURCES=fixture` replays `tests/fixtures/transmissions.jsonl` (synthetic text)
  through the whole pipeline: `uv run python run_pipeline.py --stages ingest,extract --sources fixture`.
* To test audio end to end, drop any mp3/wav named like `rail_road_20261114_153012.mp3`
  into `data/sdr/` with the transcribe stage running.

## 6. Receiver heartbeats

A channel with no transcripts is either quiet or not being listened to. To tell them apart,
every receiver writes a heartbeat that keeps coming while its channels are silent, and
`/v1/feeds/status` turns it into `receiver.state` (`not_installed` / `offline` / `online`)
and `coverage_summary` ([pulse-api.md](pulse-api.md#feeds_status)). The files live in
`RECEIVER_STATUS_DIR` (default `data/receivers`; in the container stack the
`pulse_receivers` volume, written by the SDR containers and mounted read-only into
`pulse-api`), one per receiver, named after it:

| receiver | file | written by | how often |
|---|---|---|---|
| `rail-airband` | `rail-airband.prom` | rtl_airband's stats file: `stats_filepath = "/status/rail-airband.prom";` (global, in `deploy/sdr/rail.conf`) | every `stats_update_interval` (15 s) while the dongle delivers samples |
| | `rail-airband.started` | the container's entrypoint (`deploy/docker-compose.yml`) | once, before every start |
| `traintap-eot` | `traintap-eot.heartbeat` (or `heartbeat` next to `TRAINTAP_CSV`) | traintap `--heartbeat` | about once a minute while its decode loop runs |
| | `traintap-eot.started` | `deploy/sdr/traintap_by_serial.py --started` | once, before every start |
| any other name a channel sets with `receiver:` | `<name>.prom` (rtl_airband stats format) or `<name>.heartbeat` (any file touched periodically), and `<name>.started` | you | heartbeat well under `RECEIVER_STALE_S`; marker before every start |

* The start marker (`<name>.started`) holds a boot id that is new at every start (and the
  time), written through a temp file and a rename before the receiver itself runs. A
  heartbeat can't show every restart: traintap touches its heartbeat as soon as it starts and
  the touch carries nothing else, and rtl_airband's counters may all still be 0 (before the
  first squelch opening since it last started, e.g. in a crash loop or after two quick
  redeploys). A new boot id ends the receiver's liveness run (section 8), and a receiver that
  writes no marker never makes a window quiet. Both entrypoints refuse to start the receiver
  when they can't write the marker, since a stale one would hide that restart. `/v1/feeds/status`
  doesn't use it.

* Only the file's modification time matters; a heartbeat older than `RECEIVER_STALE_S`
  (default 300 s) means `offline`. A missing file (and no recordings / packets for the
  feed in 7 days) means `not_installed`.
* rtl_airband's stats file also lists the channels it demodulates
  (`channel_activity_counter{freq="160.215",label="<channel id>"}`; the renderer sets each
  `label` to the Pulse channel id and the file template to that channel's). A feed gets a
  heartbeat from it only through the channel its recordings are filed under
  (`core/receivers.py` `heard_via`):
  * its own label **with its configured `freq_mhz`** (within 3 kHz). Its label on another
    frequency means `rail.local.conf` is older than `channels.local.yaml`: not listened to;
  * a frequency it shares with another **enabled** channel that rtl_airband demodulates once,
    under that channel (a detector on the road channel). Its traffic is then filed as that
    channel's, so `/v1/rail/activity` calls it quiet only at points that channel covers too;
  * an unlabelled line, or a label that is no channel id, resolved the way `sdr_files`
    resolves its files (by template, then frequency, first match in config order).

  A frequency filed under a **disabled** channel (an id renamed with the old entry kept
  `enabled: false`) or under a channel configured on another frequency is not listened to
  either: its recordings would be dropped or filed elsewhere. `sdr_files` counts the rail
  recordings it drops for a disabled channel (`dropped` in its heartbeat), and any in the
  window keep it from being called quiet. Re-render `rail.local.conf` after adding, renaming
  or changing channels.
* Without a heartbeat file (e.g. rtl_airband run by hand without `stats_filepath`), Pulse
  can only go by recordings: the feed is `online` for `RECEIVER_STALE_S` after each one and
  then `offline` even if the channel is merely quiet. Configure the heartbeat.
* Devices shown in `receiver.device` default to the serials in the compose file
  (`RAIL160`, `EOT457`); override them under `receivers:` in `channels.local.yaml`:
  `receivers: {rail-airband: {device: "rail-airband: RTL-SDR Blog V3, serial RAIL160"}}`.

## 7. From `not_installed` to `listening`

Until the dongles exist, every configured feed reports `receiver.state: "not_installed"`
and `coverage_summary` says `no_receiver`: the gateway can then say "no receiver yet"
instead of "quiet". When the SDRs arrive:

1. Do the one-time host steps (udev rule, DVB driver blacklist, EEPROM serials `RAIL160`
   and `EOT457`): [godseye-integration.md](godseye-integration.md#sdr).
2. Put the real channels in `config/channels.local.yaml` / `config/rail_channels.local.yaml`
   (enabled, each with `coverage.lines` and `aliases`, the eot channel with its `bias`
   point), then `uv run python scripts/render_rail_conf.py` to fill `deploy/sdr/rail.local.conf`.
3. Plug the antennas and dongles in and start the receivers:
   `docker-compose -p pulse --profile sdr up -d rail-airband traintap-eot`.
4. Check, about a minute later:
   * `docker logs rail-airband` shows the RAIL160 device opening, `docker logs traintap-eot`
     shows `serial EOT457 is device index N`.
   * `docker run --rm --network none -v pulse_receivers:/v:ro --entrypoint ls detroit-pulse:0.2.0 -lan --time-style=+%T /v`
     lists `rail-airband.prom` (rewritten every 15 s) and `traintap-eot.heartbeat`, and `.`
     as `10010 10030` with mode `drwxrwsr-x`. It also lists `rail-airband.started` and
     `traintap-eot.started` (a boot id and the start time each), rewritten at every container
     start.
   * `GET /v1/feeds/status` (through the gateway, or the `debug` profile):
     `receiver.state` is `online` for the rail and eot feeds and `coverage_summary` reads
     `{"rail_radio": "listening", "eot": "listening", ...}`, even before anyone transmits.
   * `GET /v1/rail/activity` at a covered point: `verdicts.*.channels[].listening_since`
     is set, and once that is older than the window (30 min by default) an empty point
     reads `quiet` ([8](#8-heartbeat-history-and-the-ingest-heartbeat)).
5. If a feed stays `not_installed` while others are `online`, it isn't in rtl_airband's
   channel list: re-render `rail.local.conf` and restart `rail-airband`. If everything
   stays `not_installed`, the stats file isn't being written: check `docker logs rail-airband`
   for "Cannot open output file /status/rail-airband.prom" and that the volume is
   `pulse:pulse-sdr 2775` ([godseye-integration.md](godseye-integration.md#sdr)). If a
   receiver doesn't start at all, its log says whether it couldn't write its start marker.
6. If `verdicts.rail_voice.reasons` says "the receiver opened squelch N times on <channel> in
   the window but no recording reached Pulse", rtl_airband has turned that channel's file output
   off: `docker logs rail-airband` shows "Output disabled" or "Cannot write ..., output
   disabled". Fix the cause (free disk space, the `pulse_sdr` volume's and its dated
   subdirectories' owner and mode), then restart `rail-airband`.

## 8. Heartbeat history and the ingest heartbeat

A fresh heartbeat file proves a receiver is up *now*. To call a window quiet,
`/v1/rail/activity` (`verdicts`, [pulse-api.md](pulse-api.md#rail_activity_near) item 8)
must also show that the receiver listened for the **whole** window, and that the stage that
turns its files and packets into rows did too. The ingest stage records both, in the
`liveness` table (`core/liveness.py`):

* After each completed poll, about every `INGEST_HEARTBEAT_S` (15 s), each source beats:
  `ingest:sdr_files` and `ingest:traintap`. A source that can't see its input beats
  `blind:no_watch_dir` (no `SDR_WATCH_DIR`) or `blind:no_csv` (no `TRAINTAP_CSV`): its silence
  proves nothing. `sdr_files` also reports the recordings still being written (fresh
  `.mp3.tmp` files, or files younger than `SDR_MIN_FILE_AGE_S`) per channel: a transmission in
  progress is traffic, never quiet. A stale `.tmp` left behind by a crash is ignored. It also
  reports the rail recordings it dropped because their channel is disabled (`dropped`).
* A beat is stamped with the time its poll **began**: everything the input held by then is in
  the database or in `recording_now`, so the newest beat is how far the ingest stage has
  looked. `sdr_files` polls every second and beats at once, after the poll that saw it, when a
  transmission starts or ends or a recording is dropped, not only every 15 s.
* With each beat it records its receivers' heartbeat files (`receiver:<name>`; `sdr_files`:
  the receivers of every enabled voice channel, `traintap`: the eot channels'): the file's
  mtime, the start marker's boot id, and for rtl_airband the label/frequency pairs it lists
  and its counters. A heartbeat older than the start marker was written by the process before
  the restart, and is not recorded.
* For rtl_airband it also records, per sample and channel, how many times the squelch opened
  since the previous sample (`channel_squelch_counter`), how many of those transmissions it
  dropped as shorter than `split_tx_drop_shorter_than` (`channel_split_tx_dropped_counter`) and
  for how many output loops the squelch was open (`channel_activity_counter`), in
  `receiver_squelch`; after a restart, how many since it started. While the channel's file
  output works, every other opening starts or continues a recording, and the squelch is never
  open without one being written. rtl_airband v7.0.1 (`src/output.cpp` `process_outputs`)
  turns a file output off for good after one failed open ("Output disabled") or short write
  ("Cannot write ..., output disabled": a full disk, a permission problem on `pulse_sdr` or its
  dated subdirectories) while it keeps demodulating and rewriting its stats file, so its
  counters show traffic Pulse never gets. A covering channel with no recording at all in the
  window whose squelch opened in it (more often than it dropped), or was open in it with no
  opening and no drop (a transmission that began before the window), is `unknown`, never quiet,
  until rtl_airband is restarted (after fixing the cause).
* Beats form runs (`up_since` .. `last_seen`). A beat extends the newest run when nothing
  changed (the start marker included) and it comes within that component's own max gap of the
  last one:

  | component | beats | max gap |
  |---|---|---|
  | `ingest:<source>` | every `INGEST_HEARTBEAT_S` (15 s) | 2 x 15 + 5 = 35 s |
  | `receiver:<name>` with a stats file | every `RECEIVER_STATS_INTERVAL_S` (15 s, rtl_airband) | 15 + 15 + 15 = 45 s |
  | `receiver:<name>` with a heartbeat file | every `RECEIVER_HEARTBEAT_INTERVAL_S` (60 s, traintap) | 60 + 15 + 30 = 105 s |

  (a receiver: its interval, plus the ingest stage's sampling, plus half the interval, at
  least 15 s; set another interval per receiver with `receivers: {<name>: {heartbeat_s: N}}`
  in `channels.local.yaml`). A longer gap, a receiver that stopped rewriting its file, a new
  start marker (a restart, however quickly it came back), an rtl_airband counter that went
  down, a different channel list (a re-render restarts rtl_airband) or a blind beat starts a
  new run. So a receiver or ingest stage that was down during the window, or came back in it,
  is "listening only since" its new run began. What can't be seen is a receiver that stalls
  without restarting (alive, writing nothing) and carries on within its max gap: counted from
  its last write, up to about 45 s for rtl_airband and about 105 s for traintap (a stall that
  starts right after a touch and ends just before the max gap). Runs and squelch samples are
  kept as long as the transcripts and packets (`ARCHIVE_TEXT_RETENTION_DAYS`, 365) and pruned
  by the nightly archive job (docs/archive.md), so past windows can still be judged.
* A quiet window ends where the proof ends (`window_end`): at the ingest stage's newest beat
  and the covering receivers' newest heartbeats, whichever is earliest, never at the request
  time. An ingest stage that missed two beats (35 s) has no current heartbeat: `unknown`.

The ingest stage runs in `pulse-transcribe`, which mounts `pulse_receivers` read-only at
`/data/receivers` for this. After deploying a Pulse with this change (the image, the
`liveness` and `receiver_squelch` migrations, that mount, and the receivers' entrypoints that
write the start markers: `up -d` recreates both SDR containers, which is itself a restart),
`quiet` becomes possible only once the history is as long as the window asked about; until
then, and whenever pulse-transcribe is stopped, the answer is `unknown` with a reason, never
`quiet`.

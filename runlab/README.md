# runlab: phase 1 (ingest and store)

Pulls your activities, archives the original FIT files, and turns each one into
a clean per-second stream plus summary, lap and event tables. Everything later
(EF, decoupling, verdicts, dashboard) reads from what this layer stores.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp config.example.toml config.toml
pytest                                                 # 27 tests, synthetic FIT files + fake Garmin API
```

## Usage

```bash
runlab sync                      # fetch new activities (source from config.toml)
runlab sync --source folder --path ~/Downloads/garmin_export
runlab sync --since 2026-01-01   # override the automatic window
runlab sync --force              # re-download and rebuild everything in the window
runlab status                    # counts, last sync, errors, latest runs
runlab show 22002                # one activity: summary, warnings, stream coverage
runlab reparse                   # rebuild all from archived FIT (after parser changes)
```

`python -m runlab ...` works too. Exit codes: 0 = OK, 1 = some activities failed, 2 = config/setup error.

## Sources

1. **Garmin Connect Personal API.** Create a key at Garmin Connect > Settings >
   Personal API Key, store it in the environment variable named by
   `[garmin] api_key_env` (default `GARMIN_API_KEY`) and set `source = "garmin"`:

   ```powershell
   $env:GARMIN_API_KEY = "<your key>"      # or set it permanently in Windows' user environment variables
   runlab sync --source garmin
   ```

   `runlab/ingest/garmin.py` swaps the key for a 24 h access token (renewed
   automatically), pages through
   `/activitylist-service/activities/search/activities` and downloads each
   original file from `/download-service/files/activity/<id>`. Requests are
   paced (`request_delay_s`) and 429/5xx are retried with backoff, so a long
   first backfill is slow but safe to interrupt and resume. Keys expire (30 days
   to 1 year): when sync fails with HTTP 401 on the token request, create a new key.
2. **Folder (no code).** Put `<id>.fit` (or `.zip`) and optionally `<id>.json`
   (the summary) into a folder, and set `source = "folder"`.

Keep the activity name in the summary (`activityName`); phase 3 reads tags like
`#easy` / `#long` from it. Renaming a run later is picked up on the next sync
without downloading it again.

## What gets stored

```
data/
  runlab.sqlite                       activities, laps, events, ingest_errors, sync_runs
  fit/<year>/<id>.fit                 original bytes, never modified (source of truth)
  streams/<year>/<id>.parquet         parsed stream (rebuildable from the FIT)
```

Stream columns (one row per recorded second, UTC timestamps, SI units, NaN where
the device didn't record it): `timestamp, elapsed_s, distance_m, speed_mps,
heart_rate, cadence, altitude_m, lat, lon, power_w, temperature_c,
vertical_oscillation_mm, stance_time_ms, step_length_mm`.

Notes for phase 2:
* Pauses are not removed here. They show as gaps in `timestamp` and as
  `timer/stop_all` → `timer/start` pairs in the `events` table.
* `cadence` is the FIT value (strides/min per foot, fractional part included).
  Double it for steps/min on runs.
* `temperature_c` is the watch sensor and reads high; use weather data for heat adjustment.

## Design rules

* **Idempotent** by `activity_id`: running sync twice changes nothing.
* **Archive first**: the FIT file is kept, so any parser change is a `reparse`, never a re-download.
* **Versioned**: each row records `parser_version`; bumping `PARSER_VERSION` in
  `fit_parser.py` makes the next sync rebuild old rows from the archive automatically.
* **Fault-tolerant**: a bad file is logged in `ingest_errors` and retried next
  sync; it never blocks the rest. Damaged/truncated files keep the records that
  could be read and store a warning.
* **All sports ingested** by default (swims, rides and lifting are needed later for
  the training-load model). Set `sports = ["running"]` to limit; filtered ones are
  stored as summary-only rows so they aren't re-downloaded.

## Layout

```
runlab/
  config.py                 load + validate config.toml
  cli.py                    sync / reparse / status / show
  sync.py                   sync engine and reparse
  ingest/fit_parser.py      FIT → summary, records, laps, events
  ingest/fetchers.py        Fetcher protocol, ActivityRef, FolderFetcher
  ingest/garmin.py          Garmin Connect Personal API fetcher
  store/db.py               SQLite schema and queries
  store/files.py            FIT archive and Parquet streams
tests/                      synthetic FIT builder + parser and sync tests
```

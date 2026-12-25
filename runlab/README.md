# runlab

* **Phase 1 (ingest and store):** pulls your activities, archives the original
  FIT files, and turns each one into a clean per-second stream plus summary,
  lap and event tables.
* **Phase 2 (per-run analysis):** efficiency factor, aerobic decoupling and the
  weather for every run (see [Run metrics](#run-metrics-phase-2)).

* **Phase 3 (run types and verdicts):** each run gets a type (easy, long,
  tempo...) and a verdict on whether it did its job (see
  [Run types and verdicts](#run-types-and-verdicts-phase-3)).

* **Dashboard:** a local HTML page with trends, weekly charts and a detail view per
  run (see [Dashboard](#dashboard)).

Later phases (training load, training plan) read from what these store.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp config.example.toml config.toml
pytest                                                 # 104 tests, synthetic data, no network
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
runlab analyze                   # run metrics + weather (sync already does this; --no-analyze to skip)
runlab analyze --force           # recompute all after changing [analysis] settings
runlab runs -n 30                # table: pace, HR, power, EF, decoupling, dew point, type, verdict
runlab zones                     # heart-rate zones in use (--refresh reads them from Garmin now)
runlab dashboard                 # build the dashboard and open it in your browser
runlab serve                     # dashboard at http://127.0.0.1:8765 with a Refresh (sync) button
runlab sync --lifts-only         # only Lyfta (sync also does it when [lyfta] enabled = true)
runlab sync --no-wellness        # skip Garmin sleep / HRV / resting HR / Body Battery / steps / calories
runlab eufy-login                # connect a Eufy smart scale; sync then includes your weight
runlab lifts --detail            # lifting sessions: verdict, PRs, HR; --detail lists each exercise
runlab strength                  # per-exercise progress, weekly sets per muscle, leg work before runs
runlab today --notes             # body state, which workouts fit today and what each rules out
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

## Run metrics (phase 2)

Computed for every run in `runlab/analysis/metrics.py`, stored in `run_metrics`:

* **Analysis window:** moving time only (pauses and standing/walking removed),
  after a 10-minute warm-up and before the last minute.
* **EF** = speed (m/min) / HR, and **EF power** = W / HR. Higher = fitter.
* **Decoupling** (Pa:HR for pace, Pw:HR for power): how much output per
  heartbeat drops from the first to the second half of the window. Under 5 %
  on a steady run is the usual sign of a solid aerobic base.
* **Flags** mark runs that shouldn't be compared directly: `treadmill` (wrist
  speed, no GPS), `too_short` (< 10 min window for EF, < 20 min for
  decoupling), `unsteady` (intervals), `hilly`, `hr_gaps`, `no_power`.
* **Weather** (`weather` table): temperature, dew point, humidity, apparent
  temperature and wind, averaged over the run, from Open-Meteo for outdoor
  runs. Dew point is the best single heat-stress number. Failed lookups retry
  on the next analyze. Indoor runs are stored as `indoor`.

Bump `METRICS_VERSION` in `metrics.py` when a definition changes; the next
analyze recomputes everything.

## Run types and verdicts (phase 3)

`runlab/analysis/assess.py`, stored in `run_assessments`, recomputed on every analyze.

* **Zones** (`analysis/zones.py`): read from your Garmin profile on each Garmin
  sync and kept as history in `hr_zones`, so each run uses the zones that were
  current at the time. `[athlete] lthr` or `hr_zone_floors` in config.toml
  override Garmin.
* **Type:** a tag in the run name wins (`#recovery #easy #long #tempo
  #threshold #intervals #race`). Otherwise: unsteady pace with ≥ 8 % in zone 4+
  → intervals; ≥ 75 min → long; else the zone of the average HR (after the
  warm-up): zone 1 → recovery, 2 → easy, 3 → tempo, 4+ → threshold. Races are
  only ever tagged.
* **Verdict** (`good` / `ok` / `off`): easy and recovery runs must stay out of
  zone 3+, long runs too, plus decoupling under 5 %; tempo should be mostly in
  zones 3-4, threshold in zone 4+, intervals must reach zone 4.
  `runlab show <id>` lists every check with its numbers.
* **EF vs usual:** EF compared with the median of similar runs from the last 60
  days (easy/recovery/long together, treadmill kept apart), with a note when
  the dew point was very different. Information only; it doesn't change the verdict.

## Dashboard

`runlab dashboard` writes `data/dashboard/index.html` and opens it; `sync` and
`analyze` keep it up to date. It is a plain file: no server, nothing loaded
from the internet, your data stays on your machine. Open it again any time
from that path (bookmark it).

* One tab per sport (Running, Strength); the page remembers the last one, and
  `index.html#strength` opens that tab directly.
* Filters for the period (4 weeks to all) apply to the tab; outdoor/treadmill to running.
* Aerobic efficiency and decoupling per run, weekly distance by run type,
  weekly time in heart-rate zones, weekly training time by sport, and how many
  runs of each type hit their purpose.
* Every chart has a **Table** view. Light, dark or follow the system.
* Click a run (in the table or a chart) for its verdict and checks, time in
  zones, and heart rate / pace / power / elevation over time with a shared crosshair.

Per-run streams sit in `data/dashboard/streams/` and load when you open a run.
Code: `runlab/dashboard/build.py` (data) and `template.html` (the page).

## Strength (Lyfta)

Lifting comes from [Lyfta](https://my.lyfta.app) (create a key under Community → API).
Put the key in the `LYFTA_API_KEY` environment variable and set `[lyfta] enabled = true`.

* **Sync**: every workout is stored with its raw JSON (`lift_workouts`, `lift_sets`),
  plus the catalogue of exercises you use (`lift_exercises`, for muscle groups).
  Later syncs re-read the last 7 days to pick up edits.
* **Garmin match**: each workout is linked to the Garmin strength session that
  started closest to it (within 2 h), which gives it a heart rate.
* **Analysis** (`runlab/lifts/analysis.py`, computed on the fly):
  estimated 1RM per set (Epley, 1–12 reps); per exercise and session the change
  vs the previous session (▲ +1 % or more, ▼ −2.5 % or more) and PRs; per session
  a verdict; per exercise progressing / stalled (no PR for 4 weeks over 3+
  sessions) / inactive; weekly sets per muscle group; runs within 48 h of a leg session.
  Assisted exercises are judged on assistance and reps, not 1RM.
* Lyfta gives muscles only as numeric ids; `runlab/lifts/muscles.py` names them.
* Tune thresholds under `[lyfta.strength]` (`progress_pct`, `regress_pct`,
  `stall_weeks`, `stall_sessions`, `inactive_weeks`, `leg_hours`, `leg_min_sets`).

The dashboard's **Strength** tab shows:

* **Recovery right now**: a ring per muscle (ready / recovering / fatigued), live while
  the page is open. Each set adds fatigue to its target muscles (helper muscles half),
  scaled by how close the lift was to your best; runs add leg fatigue by duration and type.
  Fatigue fades to ~10 % over 36–72 h depending on the muscle (`lifts/muscles.py`).
  A rough model, not a measurement.
* **Muscle balance**: a radar of sets per week per muscle for the last week or month,
  against the period before and a 10-sets-a-week ring, with plain-language takeaways.
* **Weekly sets** split into push / pull / legs & core.
* **Your lifts**: a card per exercise with its estimated 1RM, 4-week trend and sparkline;
  click one for its full history.
* **Sessions**: a feed with each session's verdict and PRs; click one for its exercises.

A run's details also note a leg session in the 48 h before it.

## Weight (Eufy scale)

Run `runlab eufy-login` once and type your EufyLife email and password. Only an access
token is stored (`data/eufy_token.json`, not in git), never the password. Every
`runlab sync` then reads your weigh-ins into `weigh_ins`, and the Today tab shows the trend.

* The day's weight is the first weigh-in from 04:00 on; the line is the 7-day average.
  Body fat is the scale's estimate.
* When the login expires (about monthly, Eufy decides), sync warns: run `runlab eufy-login` again.
* Open the EufyLife app after weighing if a weigh-in is missing: it uploads the data.
* Eufy has no public API. This copies the app's own requests, so it can stop working.
  To disconnect, delete `data/eufy_token.json`.

## Nutrition (FatSecret + Garmin + scale)

Set `[fatsecret] env_file` to a `.env` file with your four FatSecret OAuth 1.0 keys, and open the
dashboard with `runlab serve`. The Nutrition tab shows calories eaten vs burned, protein against a
target, and steps.

* **Food is never saved.** [FatSecret's terms](https://platform.fatsecret.com/docs/guides/storable-data)
  allow 24 hours at most, so the server fetches it when you open the tab. Nothing is ever written to
  FatSecret either. The dashboard opened as a plain file cannot show this tab.
* Steps and calories burned come from Garmin on every sync (`activity_days`). Active calories already
  include walking, so steps are never added on top.
* Today, and days under `min_day_kcal`, are shown faded and left out of averages.
* **Your maintenance** = average eaten minus the weight trend (7,700 kcal per kg) over the last 4 weeks.
  It needs weigh-ins across 21 days (at least 10) and complete food on 70 % of the days. The ± is scale
  noise only. "Eaten vs maintenance" uses this number, not Garmin's burn, whose resting part is a
  fixed formula rather than a measurement. If you always under-log, it comes out low by the same amount, so it still works as a target.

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
  cli.py                    sync / reparse / status / show / runs / lifts / strength / ...
  sync.py                   sync engine and reparse
  ingest/fit_parser.py      FIT → summary, records, laps, events
  ingest/fetchers.py        Fetcher protocol, ActivityRef, FolderFetcher
  ingest/garmin.py          Garmin Connect Personal API fetcher
  nutrition.py              daily steps and burn, food vs burn, maintenance calories
  fatsecret.py              FatSecret diary client (read-only, in memory)
  weight.py                 Eufy scale: login, weigh-ins, 7-day average
  store/db.py               SQLite schema and queries
  store/files.py            FIT archive and Parquet streams
  analysis/metrics.py       EF, decoupling, flags (pure functions on a stream)
  analysis/weather.py       Open-Meteo lookup
  analysis/runner.py        `analyze`: which runs need work, storing results
  analysis/zones.py         heart-rate zones: Garmin profile, config override, history
  analysis/assess.py        run type, verdict checks, EF baseline
  dashboard/build.py        dashboard data export and stream files
  dashboard/template.html   the dashboard page (vanilla JS + SVG, no dependencies)
  lifts/lyfta.py            Lyfta API client
  lifts/sync.py             Lyfta sync, parsing, Garmin matching
  lifts/analysis.py         e1RM, verdicts, PRs, stalls, weekly sets, leg work before runs
  lifts/muscles.py          Lyfta muscle ids → muscle groups
tests/                      synthetic FIT builder, fake APIs, parser/sync/analysis tests
```

## Today: what fits now

The **Today** tab (first in the dashboard) and `runlab today` answer "what should I do
today?". Three parts:

* **Body state** (fresh / normal / tired / run down) from last night's sleep vs Garmin's
  sleep need, HRV vs your normal band, resting HR vs its 7-day average, overnight Body
  Battery, and the last 3 days of training load vs your usual. Synced from the Garmin
  Personal API on every `runlab sync` (table `wellness_days`).
* **Muscle recovery** from every session of the last two weeks, on one scale
  (set-equivalents): lifts by sets x how heavy; runs, swims and other sports by
  duration x effort (heart-rate TRIMP), spread over the muscles each sport uses
  (`SPORT_MUSCLES` in `lifts/muscles.py`). An easy 40-minute run counts ~2.5 sets on the
  calves, a tempo ~4, a 2-hour long run about a leg day.
* **What fits**: your saved Lyfta workouts (`[plan]`, synced into `lift_templates`, so a
  new program appears by itself) plus easy run, quality run, long run, swim and rest.
  Each is Go / Caution / Wait from how recovered its muscles are and whether its
  intensity suits your body state, ranked by what is due (muscles under 10 sets this
  week, days since you last did it). The day is judged as a whole, at your usual
  training time. Under each option: what it would **rule out** later the same day and
  tomorrow (simulated: the options it would push to caution or wait).
* Endurance fatigue clears faster than lifting soreness: an easy run or swim fades in
  half a muscle's lifting recovery time, a tempo in 0.65, a long run in 0.8.

A rough model, not a measurement: how you feel wins. With `runlab serve` the tab is
recomputed on every visit; the file version shows the state at the last build.

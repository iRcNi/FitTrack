"""SQLite storage: one row per activity, plus laps, events, errors and sync history.

Times are stored as ISO-8601 strings. UTC values always carry '+00:00', so
string ordering equals time ordering.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

SCHEMA_VERSION = 8  # v2: run_metrics, weather; v3: hr_zones, run_assessments; v4/v5: lift_*; v6: wellness_days, lift_templates; v7: weigh_ins; v8: activity_days (CREATE IF NOT EXISTS: upgrades in place)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    activity_id               TEXT PRIMARY KEY,
    status                    TEXT NOT NULL CHECK (status IN ('ok', 'filtered')),
    name                      TEXT,
    sport                     TEXT,
    sub_sport                 TEXT,
    start_time_utc            TEXT,
    local_offset_s            INTEGER,
    start_time_local          TEXT,
    elapsed_s                 REAL,
    timer_s                   REAL,
    distance_m                REAL,
    avg_speed_mps             REAL,
    max_speed_mps             REAL,
    avg_hr                    REAL,
    max_hr                    REAL,
    avg_cadence               REAL,
    ascent_m                  REAL,
    descent_m                 REAL,
    calories                  REAL,
    training_effect           REAL,
    anaerobic_training_effect REAL,
    n_records                 INTEGER,
    n_sessions                INTEGER,
    has_hr                    INTEGER,
    has_gps                   INTEGER,
    has_power                 INTEGER,
    device                    TEXT,
    fit_sha256                TEXT NOT NULL,
    fit_file                  TEXT NOT NULL,   -- relative to data_dir
    stream_file               TEXT,            -- relative to data_dir; NULL when filtered
    parser_version            INTEGER NOT NULL,
    parse_warnings            TEXT,            -- JSON list
    summary_json              TEXT,            -- raw summary from the fetcher
    ingested_at               TEXT NOT NULL,
    updated_at                TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_activities_start ON activities (start_time_utc);
CREATE INDEX IF NOT EXISTS ix_activities_sport ON activities (sport);

CREATE TABLE IF NOT EXISTS laps (
    activity_id    TEXT NOT NULL REFERENCES activities (activity_id) ON DELETE CASCADE,
    lap_index      INTEGER NOT NULL,
    start_time_utc TEXT,
    elapsed_s      REAL,
    timer_s        REAL,
    distance_m     REAL,
    avg_speed_mps  REAL,
    avg_hr         REAL,
    max_hr         REAL,
    avg_cadence    REAL,
    ascent_m       REAL,
    trigger        TEXT,
    PRIMARY KEY (activity_id, lap_index)
);

CREATE TABLE IF NOT EXISTS events (
    activity_id   TEXT NOT NULL REFERENCES activities (activity_id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    timestamp_utc TEXT,
    event         TEXT,
    event_type    TEXT,
    PRIMARY KEY (activity_id, seq)
);

CREATE TABLE IF NOT EXISTS ingest_errors (
    activity_id TEXT PRIMARY KEY,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    attempts    INTEGER NOT NULL,
    error       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_metrics (
    activity_id          TEXT PRIMARY KEY REFERENCES activities (activity_id) ON DELETE CASCADE,
    metrics_version      INTEGER NOT NULL,
    computed_at          TEXT NOT NULL,
    source_sha256        TEXT,              -- fit_sha256 the metrics were computed from
    is_treadmill         INTEGER,
    moving_s             REAL,
    window_s             REAL,              -- analysed part: after warm-up, before cool-down
    window_distance_m    REAL,
    avg_speed_mps        REAL,
    avg_hr               REAL,
    avg_power_w          REAL,
    avg_cadence_spm      REAL,
    window_ascent_m      REAL,
    ef_speed             REAL,              -- m/min per bpm
    ef_power             REAL,              -- W per bpm
    decoupling_speed_pct REAL,              -- Pa:HR
    decoupling_power_pct REAL,              -- Pw:HR
    hr_drift_bpm         REAL,
    speed_cv             REAL,
    power_cv             REAL,
    hr_gap_share         REAL,
    flags                TEXT               -- JSON list
);

CREATE TABLE IF NOT EXISTS weather (
    activity_id     TEXT PRIMARY KEY REFERENCES activities (activity_id) ON DELETE CASCADE,
    status          TEXT NOT NULL CHECK (status IN ('ok', 'error', 'indoor', 'no_gps')),
    source          TEXT,
    lat             REAL,                   -- rounded position actually sent
    lon             REAL,
    temp_c          REAL,
    dew_point_c     REAL,
    humidity_pct    REAL,
    apparent_temp_c REAL,
    wind_kph        REAL,
    error           TEXT,
    fetched_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hr_zones (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at TEXT NOT NULL,                -- zones valid from here on
    source     TEXT NOT NULL,
    sport      TEXT,
    method     TEXT,
    resting_hr INTEGER,
    lthr       INTEGER,
    max_hr     INTEGER,
    floors     TEXT NOT NULL,                -- JSON [z1, z2, z3, z4, z5] floors in bpm
    raw_json   TEXT
);

CREATE TABLE IF NOT EXISTS run_assessments (
    activity_id      TEXT PRIMARY KEY REFERENCES activities (activity_id) ON DELETE CASCADE,
    assess_version   INTEGER NOT NULL,
    computed_at      TEXT NOT NULL,
    run_type         TEXT NOT NULL,          -- recovery, easy, long, tempo, threshold, intervals, race
    type_source      TEXT NOT NULL,          -- tag or auto
    type_reason      TEXT,
    zones_key        TEXT,                   -- zone set used; NULL when no zones are known
    tiz_sha256       TEXT,                   -- fit_sha256 the time-in-zone was computed from
    time_in_zones    TEXT,                   -- JSON [z0..z5] shares of the analysis window
    verdict          TEXT NOT NULL,          -- good, ok, off, n/a
    summary          TEXT,
    checks           TEXT,                   -- JSON list of {name, status, message}
    baseline_ef      REAL,
    baseline_n       INTEGER,
    ef_delta_pct     REAL
);

CREATE TABLE IF NOT EXISTS lift_workouts (
    workout_id         TEXT PRIMARY KEY,          -- Lyfta workout id
    title              TEXT,
    performed_at_utc   TEXT,                      -- workout_perform_date
    body_weight        REAL,
    total_volume       REAL,                      -- as reported by Lyfta
    n_exercises        INTEGER,
    n_sets             INTEGER,
    garmin_activity_id TEXT,                      -- matched Garmin strength session, if any
    match_delta_s      REAL,                      -- start-time difference of that match
    raw_json           TEXT NOT NULL,             -- the workout exactly as Lyfta returned it
    synced_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_lift_workouts_time ON lift_workouts (performed_at_utc);

CREATE TABLE IF NOT EXISTS lift_sets (
    workout_id     TEXT NOT NULL REFERENCES lift_workouts (workout_id) ON DELETE CASCADE,
    exercise_index INTEGER NOT NULL,              -- order of the exercise in the workout
    set_index      INTEGER NOT NULL,              -- order of the set within the exercise
    exercise_id    TEXT,
    exercise_name  TEXT,
    exercise_type  TEXT,                          -- e.g. weight_reps
    set_type_id    TEXT,
    weight         REAL,                          -- in the unit of the Lyfta account
    reps           REAL,
    rir            REAL,                          -- reps in reserve
    duration_s     REAL,
    distance       REAL,
    is_completed   INTEGER,
    record_type    TEXT,                          -- Lyfta's own PR marker, if any
    record_level   TEXT,
    record_value   TEXT,
    PRIMARY KEY (workout_id, exercise_index, set_index)
);
CREATE INDEX IF NOT EXISTS ix_lift_sets_exercise ON lift_sets (exercise_id);

CREATE TABLE IF NOT EXISTS lift_exercises (     -- Lyfta's catalogue entry for each exercise you use
    exercise_id     TEXT PRIMARY KEY,
    name            TEXT,
    exercise_type   TEXT,
    body_part_ids   TEXT,             -- JSON lists of Lyfta ids (see lifts/muscles.py)
    target_ids      TEXT,
    synergist_ids   TEXT,
    raw_json        TEXT NOT NULL,
    synced_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lift_sync_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    since       TEXT,
    new         INTEGER DEFAULT 0,
    updated     INTEGER DEFAULT 0,
    unchanged   INTEGER DEFAULT 0,
    failed      INTEGER DEFAULT 0,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS wellness_days (      -- Garmin sleep / HRV / resting HR / Body Battery, per morning
    day             TEXT PRIMARY KEY,  -- local calendar date the night ends on (YYYY-MM-DD)
    sleep_s         REAL,
    deep_s          REAL,
    rem_s           REAL,
    awake_s         REAL,
    sleep_score     REAL,
    sleep_need_s    REAL,
    sleep_end_utc   TEXT,
    hrv_night       REAL,              -- last-night average (ms)
    hrv_week        REAL,
    hrv_low         REAL,              -- Garmin's balanced band for you
    hrv_high        REAL,
    hrv_status      TEXT,
    rhr             REAL,
    rhr_7d          REAL,
    bb_high         REAL,              -- highest Body Battery of the day (usually on waking)
    bb_last         REAL,
    bb_last_utc     TEXT,
    bb_charged      REAL,
    bb_drained      REAL,
    raw_json        TEXT NOT NULL,
    synced_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity_days (      -- Garmin steps and calories per local day
    day             TEXT PRIMARY KEY,
    steps           REAL,
    step_goal       REAL,
    kcal_resting    REAL,
    kcal_active     REAL,              -- includes walking and workouts
    kcal_total      REAL,
    synced_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weigh_ins (          -- Eufy smart scale, one row per weigh-in
    profile         TEXT NOT NULL,     -- Eufy's id for the person
    weighed_at_utc  TEXT NOT NULL,
    weight_kg       REAL NOT NULL,
    body_fat_pct    REAL,              -- the scale's estimate; empty when it only measured weight
    synced_at       TEXT NOT NULL,
    PRIMARY KEY (profile, weighed_at_utc)
);
CREATE TABLE IF NOT EXISTS lift_templates (      -- saved Lyfta workouts: the program you choose from
    template_id     TEXT PRIMARY KEY,
    title           TEXT,
    exercises_json  TEXT NOT NULL,     -- [{exercise_id, name, sets}]
    date_created    TEXT,
    date_updated    TEXT,
    raw_json        TEXT NOT NULL,
    synced_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    source      TEXT NOT NULL,
    since       TEXT,
    new         INTEGER DEFAULT 0,
    updated     INTEGER DEFAULT 0,
    skipped     INTEGER DEFAULT 0,
    failed      INTEGER DEFAULT 0
);
"""

ACTIVITY_COLUMNS = (
    "activity_id", "status", "name", "sport", "sub_sport", "start_time_utc", "local_offset_s",
    "start_time_local", "elapsed_s", "timer_s", "distance_m", "avg_speed_mps", "max_speed_mps",
    "avg_hr", "max_hr", "avg_cadence", "ascent_m", "descent_m", "calories", "training_effect",
    "anaerobic_training_effect", "n_records", "n_sessions", "has_hr", "has_gps", "has_power",
    "device", "fit_sha256", "fit_file", "stream_file", "parser_version", "parse_warnings",
    "summary_json", "ingested_at", "updated_at",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def iso(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and pd.isna(value)) or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.isoformat()
    return str(value)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(f"database schema v{version} is newer than this code (v{SCHEMA_VERSION})")
    if version < SCHEMA_VERSION:
        with conn:
            conn.executescript(_SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return conn


# ------------------------------------------------------------- activities

def get_activity(conn: sqlite3.Connection, activity_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM activities WHERE activity_id = ?", (activity_id,)).fetchone()


def upsert_activity(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    """Insert or replace one activity. Call inside a transaction."""
    unknown = set(row) - set(ACTIVITY_COLUMNS)
    if unknown:
        raise KeyError(f"unknown activity columns: {sorted(unknown)}")
    cols = list(row)
    placeholders = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("activity_id", "ingested_at"))
    conn.execute(
        f"INSERT INTO activities ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT (activity_id) DO UPDATE SET {updates}",
        [row[c] for c in cols],
    )


def update_metadata(conn: sqlite3.Connection, activity_id: str, name: str | None, summary_json: str) -> None:
    conn.execute(
        "UPDATE activities SET name = ?, summary_json = ?, updated_at = ? WHERE activity_id = ?",
        (name, summary_json, now_iso(), activity_id),
    )


def replace_laps(conn: sqlite3.Connection, activity_id: str, laps: pd.DataFrame) -> None:
    conn.execute("DELETE FROM laps WHERE activity_id = ?", (activity_id,))
    conn.executemany(
        "INSERT INTO laps VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(activity_id, int(r.lap_index), iso(r.start_time), _f(r.elapsed_s), _f(r.timer_s),
          _f(r.distance_m), _f(r.avg_speed_mps), _f(r.avg_hr), _f(r.max_hr), _f(r.avg_cadence),
          _f(r.ascent_m), r.trigger) for r in laps.itertuples(index=False)],
    )


def replace_events(conn: sqlite3.Connection, activity_id: str, events: pd.DataFrame) -> None:
    conn.execute("DELETE FROM events WHERE activity_id = ?", (activity_id,))
    conn.executemany(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
        [(activity_id, i, iso(r.timestamp), r.event, r.event_type)
         for i, r in enumerate(events.itertuples(index=False))],
    )


def latest_start(conn: sqlite3.Connection) -> datetime | None:
    value = conn.execute("SELECT MAX(start_time_utc) FROM activities").fetchone()[0]
    return datetime.fromisoformat(value) if value else None


def all_activity_ids(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT activity_id FROM activities ORDER BY start_time_utc")]


def _f(value: Any) -> float | None:
    return None if value is None or pd.isna(value) else float(value)


# ----------------------------------------------------------------- errors

def record_error(conn: sqlite3.Connection, activity_id: str, error: str) -> None:
    ts = now_iso()
    with conn:
        conn.execute(
            "INSERT INTO ingest_errors VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT (activity_id) DO UPDATE SET last_seen = excluded.last_seen, "
            "attempts = attempts + 1, error = excluded.error",
            (activity_id, ts, ts, error[:2000]),
        )


def clear_error(conn: sqlite3.Connection, activity_id: str) -> None:
    conn.execute("DELETE FROM ingest_errors WHERE activity_id = ?", (activity_id,))


# ------------------------------------------------------------- sync runs

def start_sync_run(conn: sqlite3.Connection, source: str, since: datetime | None) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO sync_runs (started_at, source, since) VALUES (?, ?, ?)",
            (now_iso(), source, iso(since)),
        )
    return int(cur.lastrowid)


def finish_sync_run(conn: sqlite3.Connection, run_id: int, counts: dict[str, int]) -> None:
    with conn:
        conn.execute(
            "UPDATE sync_runs SET finished_at = ?, new = ?, updated = ?, skipped = ?, failed = ? "
            "WHERE id = ?",
            (now_iso(), counts["new"], counts["updated"], counts["skipped"], counts["failed"], run_id),
        )


# ---------------------------------------------------------- run metrics

def _upsert(conn: sqlite3.Connection, table: str, row: dict[str, Any]) -> None:
    cols = list(row)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT (activity_id) DO UPDATE SET "
        + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "activity_id"),
        [row[c] for c in cols],
    )


def upsert_run_metrics(conn: sqlite3.Connection, activity_id: str, metrics: dict[str, Any],
                       source_sha256: str | None) -> None:
    row = {**metrics, "activity_id": activity_id, "computed_at": now_iso(),
           "source_sha256": source_sha256, "flags": dumps(metrics.get("flags", []))}
    _upsert(conn, "run_metrics", row)


def upsert_weather(conn: sqlite3.Connection, activity_id: str, row: dict[str, Any]) -> None:
    _upsert(conn, "weather", {**row, "activity_id": activity_id, "fetched_at": now_iso()})


def upsert_assessment(conn: sqlite3.Connection, activity_id: str, row: dict[str, Any],
                      tiz_sha256: str | None) -> None:
    _upsert(conn, "run_assessments", {**row, "activity_id": activity_id, "computed_at": now_iso(),
                                      "tiz_sha256": tiz_sha256})


def dumps(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True, ensure_ascii=False)


def iter_rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, tuple(params)).fetchall()

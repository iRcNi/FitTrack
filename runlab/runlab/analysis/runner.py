"""`runlab analyze`: compute run metrics and look up weather for stored runs.

Idempotent like sync: a run is recomputed only when it has no metrics yet,
METRICS_VERSION changed, its FIT file changed, or ``force`` is set. Weather is
fetched once per outdoor run; failed lookups are retried on the next analyze.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from ..config import Config, ConfigError
from ..store import db
from ..store.files import FileStore
from . import weather as wx
from .assess import ASSESS_VERSION, AssessSettings, RunInput, assess, time_in_zones
from .metrics import METRICS_VERSION, AnalysisSettings, analyze_run, start_position
from .zones import ZoneResolver

log = logging.getLogger("runlab.analyze")

INDOOR_SUB_SPORTS = {"treadmill", "indoor_running", "virtual_activity"}


@dataclass
class AnalyzeResult:
    analyzed: int = 0
    skipped: int = 0
    weather: int = 0
    assessed: int = 0
    failed: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


def is_indoor(row: sqlite3.Row) -> bool:
    return (row["sub_sport"] or "") in INDOOR_SUB_SPORTS or not row["has_gps"]


def _weather_enabled(cfg: Config) -> bool:
    value = cfg.weather.get("enabled", True)
    if not isinstance(value, bool):
        raise ConfigError("[weather] enabled must be true or false")
    return value


def analyze(cfg: Config, ids: list[str] | None = None, *, force: bool = False,
            weather: bool = True, http_get: wx.HttpGet | None = None,
            now: datetime | None = None, sleep: Callable[[float], None] = time.sleep) -> AnalyzeResult:
    settings = AnalysisSettings.from_dict(cfg.analysis)
    want_weather = weather and _weather_enabled(cfg)
    conn = db.connect(cfg.db_path)
    store = FileStore(cfg.data_dir)
    result = AnalyzeResult()
    try:
        sql = ("SELECT a.*, m.metrics_version AS m_version, m.source_sha256 AS m_sha, "
               "w.status AS w_status FROM activities a "
               "LEFT JOIN run_metrics m USING (activity_id) LEFT JOIN weather w USING (activity_id) "
               "WHERE a.sport = 'running' AND a.status = 'ok' AND a.stream_file IS NOT NULL")
        params: list[Any] = []
        if ids:
            sql += f" AND a.activity_id IN ({', '.join('?' for _ in ids)})"
            params = list(ids)
        rows = conn.execute(sql + " ORDER BY a.start_time_utc", params).fetchall()

        for row in rows:
            aid = row["activity_id"]
            need_metrics = force or row["m_version"] != METRICS_VERSION or row["m_sha"] != row["fit_sha256"]
            need_weather = want_weather and (force or row["w_status"] in (None, "error"))
            if not (need_metrics or need_weather):
                result.skipped += 1
                continue
            try:
                stream = store.read_stream(row["stream_file"])
                indoor = is_indoor(row)
                if need_metrics:
                    metrics = analyze_run(stream, treadmill=indoor, settings=settings)
                    with conn:
                        db.upsert_run_metrics(conn, aid, metrics, row["fit_sha256"])
                    result.analyzed += 1
                    log.info("metrics  %s %s EF %s  dec %s%%  %s", aid, (row["start_time_local"] or "")[:10],
                             metrics["ef_speed"], metrics["decoupling_speed_pct"],
                             ",".join(metrics["flags"]) or "-")
                if need_weather:
                    if _store_weather(conn, row, stream, indoor, http_get, now):
                        result.weather += 1
                        sleep(0.2)               # be polite to the free API
            except Exception as exc:  # one bad run must not stop the rest
                result.failed += 1
                result.errors.append((aid, f"{type(exc).__name__}: {exc}"))
                log.error("failed   %s: %s", aid, exc)
        assess_all(conn, store, cfg, settings, result)
    finally:
        conn.close()
    return result


METRIC_KEYS = ("moving_s", "window_s", "ef_speed", "ef_power", "decoupling_speed_pct",
               "decoupling_power_pct", "speed_cv", "power_cv")


def assess_all(conn: sqlite3.Connection, store: FileStore, cfg: Config,
               settings: AnalysisSettings, result: AnalyzeResult) -> None:
    """(Re)assess every analysed run in date order.

    Cheap: time-in-zone is reused unless the zones, the FIT file or the rules
    changed; types, verdicts and baselines are recomputed every time because a
    newly synced older run can change the baseline of later ones.
    """
    s = AssessSettings.from_dict(cfg.assess)
    resolver = ZoneResolver(conn, cfg.athlete)
    rows = conn.execute(
        "SELECT a.activity_id AS aid, a.name, a.start_time_utc, a.sub_sport, a.has_gps, a.fit_sha256, "
        "a.stream_file, m.*, w.status AS w_status, w.dew_point_c, r.zones_key AS r_zones, "
        "r.tiz_sha256 AS r_sha, r.assess_version AS r_version, r.time_in_zones AS r_tiz "
        "FROM activities a JOIN run_metrics m USING (activity_id) "
        "LEFT JOIN weather w USING (activity_id) LEFT JOIN run_assessments r USING (activity_id) "
        "ORDER BY a.start_time_utc").fetchall()
    history: list[RunInput] = []
    for row in rows:
        aid = row["aid"]
        try:
            zones = resolver.for_run(row["start_time_utc"])
            tiz = None
            if zones is not None:
                if (row["r_tiz"] and row["r_zones"] == zones.key and row["r_sha"] == row["fit_sha256"]
                        and row["r_version"] == ASSESS_VERSION):
                    tiz = json.loads(row["r_tiz"])
                else:
                    tiz = time_in_zones(store.read_stream(row["stream_file"]), zones, settings)
            metrics = {k: row[k] for k in METRIC_KEYS}
            metrics["flags"] = json.loads(row["flags"] or "[]")
            run = RunInput(aid, row["start_time_utc"], row["name"], is_indoor(row), metrics,
                           row["dew_point_c"] if row["w_status"] == "ok" else None)
            assessed = assess(run, tiz, zones, history, s)
            with conn:
                db.upsert_assessment(conn, aid, assessed, row["fit_sha256"])
            history.append(run)
            result.assessed += 1
        except Exception as exc:
            result.failed += 1
            result.errors.append((aid, f"assess: {type(exc).__name__}: {exc}"))
            log.error("assess   %s: %s", aid, exc)


def _store_weather(conn, row, stream, indoor, http_get, now) -> bool:
    """Look up and store weather for one run. Returns True if the API was called."""
    aid = row["activity_id"]
    if indoor:
        with conn:
            db.upsert_weather(conn, aid, {"status": "indoor"})
        return False
    pos = start_position(stream)
    if pos is None:
        with conn:
            db.upsert_weather(conn, aid, {"status": "no_gps"})
        return False
    start = datetime.fromisoformat(row["start_time_utc"])
    end = start + timedelta(seconds=row["elapsed_s"] or row["timer_s"] or 0)
    kwargs: dict[str, Any] = {"now": now}
    if http_get is not None:
        kwargs["http_get"] = http_get
    try:
        values = wx.lookup(pos[0], pos[1], start, end, **kwargs)
        record = {"status": "ok", "error": None, **values}
        log.info("weather  %s %.1f°C dew %.1f°C (%s)", aid, values["temp_c"], values["dew_point_c"],
                 values["source"])
    except wx.WeatherError as exc:
        record = {"status": "error", "error": str(exc)[:500]}
        log.warning("weather  %s unavailable: %s", aid, exc)
    with conn:
        db.upsert_weather(conn, aid, record)
    return True


def run_table(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT a.activity_id, a.name, a.start_time_local, a.start_time_utc, a.distance_m, "
        "m.*, w.status AS w_status, w.temp_c, w.dew_point_c, "
        "r.run_type, r.type_source, r.verdict, r.summary, r.ef_delta_pct FROM activities a "
        "JOIN run_metrics m USING (activity_id) LEFT JOIN weather w USING (activity_id) "
        "LEFT JOIN run_assessments r USING (activity_id) "
        "ORDER BY a.start_time_utc DESC LIMIT ?", (limit,)).fetchall()


def flags_of(row: sqlite3.Row) -> list[str]:
    return json.loads(row["flags"] or "[]")

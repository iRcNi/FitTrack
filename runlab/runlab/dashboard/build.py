"""Build the local dashboard from the database.

Output (under ``data_dir/dashboard``, opened straight from disk, no server):
    index.html                 the page, with all run summaries embedded as JSON
    streams/<id>-<sha8>.js     per-run stream (5 s buckets), loaded when a run is opened

Stream files are named after the FIT file's hash, so they are only rewritten
when a run changes; files for runs that no longer exist are removed. Nothing
in the page loads from the internet.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..config import Config
from ..store import db
from ..store.files import FileStore

BUCKET_S = 5
TEMPLATE = "template.html"
DATA_MARKER = "/*__RUNLAB_DATA__*/null"


def _num(value: Any, digits: int | None = None) -> float | int | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return round(f, digits) if digits is not None else f


def _json_for_script(obj: Any) -> str:
    """JSON safe to embed inside a <script> element."""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.replace("</", "<\\/").replace("<!--", "<\\!--")


def _runs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT a.activity_id AS id, a.name, a.sub_sport, a.start_time_utc, a.start_time_local, "
        "a.distance_m, a.timer_s, a.elapsed_s, a.avg_hr AS session_hr, a.max_hr, a.ascent_m, "
        "a.training_effect, a.fit_sha256, a.stream_file, "
        "m.moving_s, m.window_s, m.avg_speed_mps, m.avg_hr, m.avg_power_w, m.avg_cadence_spm, "
        "m.ef_speed, m.ef_power, m.decoupling_speed_pct, m.decoupling_power_pct, m.hr_drift_bpm, "
        "m.flags, w.status AS w_status, w.temp_c, w.dew_point_c, w.humidity_pct, w.apparent_temp_c, "
        "w.wind_kph, r.run_type, r.type_source, r.type_reason, r.verdict, r.summary, r.checks, "
        "r.time_in_zones, r.zones_key, r.baseline_ef, r.baseline_n, r.ef_delta_pct "
        "FROM activities a JOIN run_metrics m USING (activity_id) "
        "LEFT JOIN weather w USING (activity_id) LEFT JOIN run_assessments r USING (activity_id) "
        "WHERE a.sport = 'running' AND a.status = 'ok' ORDER BY a.start_time_utc").fetchall()
    out = []
    for r in rows:
        flags = json.loads(r["flags"] or "[]")
        tiz = json.loads(r["time_in_zones"]) if r["time_in_zones"] else None
        weather_ok = r["w_status"] == "ok"
        out.append({
            "id": r["id"],
            "name": r["name"] or "Run",
            "start": r["start_time_utc"],
            "local": (r["start_time_local"] or r["start_time_utc"] or "")[:16],
            "treadmill": "treadmill" in flags,
            "km": _num((r["distance_m"] or 0) / 1000, 2),
            "moving_s": _num(r["moving_s"], 0),
            "speed": _num(r["avg_speed_mps"], 3),
            "hr": _num(r["avg_hr"] if r["avg_hr"] is not None else r["session_hr"], 0),
            "max_hr": _num(r["max_hr"], 0),
            "power": _num(r["avg_power_w"], 0),
            "cadence": _num(r["avg_cadence_spm"], 0),
            "ascent": _num(r["ascent_m"], 0),
            "ef": _num(r["ef_speed"], 4),
            "ef_power": _num(r["ef_power"], 4),
            "dec": _num(r["decoupling_speed_pct"], 1),
            "dec_power": _num(r["decoupling_power_pct"], 1),
            "hr_drift": _num(r["hr_drift_bpm"], 1),
            "flags": flags,
            "weather": {
                "temp": _num(r["temp_c"], 1), "dew": _num(r["dew_point_c"], 1),
                "humidity": _num(r["humidity_pct"], 0), "feels": _num(r["apparent_temp_c"], 1),
                "wind": _num(r["wind_kph"], 0),
            } if weather_ok else None,
            "type": r["run_type"] or "unknown",
            "type_source": r["type_source"],
            "type_reason": r["type_reason"],
            "verdict": r["verdict"] or "n/a",
            "summary": r["summary"],
            "checks": json.loads(r["checks"] or "[]"),
            "tiz": tiz,
            "zones_key": r["zones_key"],
            "baseline_ef": _num(r["baseline_ef"], 4),
            "baseline_n": r["baseline_n"],
            "ef_delta": _num(r["ef_delta_pct"], 1),
            "stream": None,                      # filled in by build_dashboard
        })
    return out


def _other_activities(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Non-running activities, for weekly training time and the calendar."""
    return [
        {"id": r["activity_id"], "name": r["name"], "start": r["start_time_utc"], "sport": r["sport"] or "other",
         "sub_sport": r["sub_sport"], "minutes": _num((r["timer_s"] or r["elapsed_s"] or 0) / 60, 1)}
        for r in conn.execute(
            "SELECT activity_id, name, sport, sub_sport, start_time_utc, timer_s, elapsed_s FROM activities "
            "WHERE sport != 'running' ORDER BY start_time_utc")
    ]


def _zones(conn: sqlite3.Connection, athlete: dict[str, Any]) -> dict[str, Any]:
    from ..analysis.zones import ZoneResolver
    resolver = ZoneResolver(conn, athlete)
    sets = {}
    if resolver.override is not None:
        sets[resolver.override.key] = list(resolver.override.floors)
    for _, z in resolver.history:
        sets[z.key] = list(z.floors)
    latest = resolver.latest()
    return {"sets": sets, "latest": latest.key if latest else None,
            "describe": latest.describe() if latest else None}


def downsample(stream: pd.DataFrame, bucket_s: int = BUCKET_S) -> dict[str, list]:
    """Stream averaged into ``bucket_s`` buckets of elapsed time. Pauses stay as gaps."""
    df = stream.dropna(subset=["elapsed_s"])
    if df.empty:
        return {"t": [], "hr": [], "pace": [], "power": [], "alt": []}
    bucket = (df["elapsed_s"] // bucket_s).astype(int)
    cols = {"hr": "heart_rate", "speed": "speed_mps", "power": "power_w", "alt": "altitude_m"}
    agg = df.groupby(bucket)[[c for c in cols.values()]].mean()
    speed = agg["speed_mps"].where(agg["speed_mps"] >= 0.5)          # standing: no pace
    pace = (1000.0 / speed).where(lambda s: s <= 1200)                 # s/km, slower than 20:00 dropped

    def clean(series: pd.Series, digits: int) -> list:
        return [None if (v is None or (isinstance(v, float) and np.isnan(v))) else round(float(v), digits)
                for v in series.tolist()]

    return {
        "t": [int(i * bucket_s) for i in agg.index],
        "hr": clean(agg["heart_rate"], 0),
        "pace": clean(pace, 0),
        "power": clean(agg["power_w"], 0),
        "alt": clean(agg["altitude_m"], 1),
    }


def _lifts(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any] | None:
    """Lyfta workouts, per-exercise progress and leg work before runs (None if no lifts)."""
    from ..lifts.analysis import StrengthSettings, exercise_status, leg_work_before_runs, load
    from ..lifts.muscles import GROUP_ORDER, RECOVERY_HOURS, REGION
    st = StrengthSettings.from_dict(cfg.lyfta.get("strength"))
    workouts = load(conn, st)
    if not workouts:
        return None
    history: dict[str, list] = {}
    out_w = []
    for w in workouts:
        exs = []
        for e in w.exercises:
            exs.append({"id": e.exercise_id, "name": e.name, "groups": e.groups, "syn": e.syn_groups,
                        "intensity": e.intensity, "sets": e.sets,
                        "top": [_num(e.top_weight, 2), _num(e.top_reps, 0)] if e.top_weight is not None else None,
                        "assisted": e.assisted, "e1rm": _num(e.best_e1rm, 1), "change": _num(e.change_pct, 1),
                        "outcome": e.outcome, "pr": e.pr})
            if e.best_e1rm is not None:
                history.setdefault(e.exercise_id, []).append(
                    {"start": w.when.isoformat(), "wid": w.workout_id, "e1rm": _num(e.best_e1rm, 1),
                     "top": [_num(e.top_weight, 2), _num(e.top_reps, 0)], "pr": e.pr})
        out_w.append({"id": w.workout_id, "start": w.when.isoformat(), "title": w.title or "Workout",
                      "sets": w.sets, "volume": _num(w.volume, 0),
                      "minutes": _num(w.duration_s / 60, 0) if w.duration_s else None, "hr": _num(w.avg_hr, 0),
                      "garmin": w.garmin_activity_id, "verdict": w.verdict, "counts": w.counts(), "prs": w.prs,
                      "leg_sets": w.leg_sets, "exercises": exs})
    status = [{"id": s.exercise_id, "name": s.name, "groups": s.groups, "status": s.status, "sessions": s.sessions,
               "first": s.first.isoformat(), "last": s.last.isoformat(), "best": _num(s.best_e1rm, 1),
               "e1rm": _num(s.last_e1rm, 1), "top": s.last_top, "trend": _num(s.trend_pct, 1),
               "last_pr": s.last_pr.isoformat() if s.last_pr else None, "since_pr": s.sessions_since_pr,
               "history": history.get(s.exercise_id, [])} for s in exercise_status(workouts, st)]
    return {"workouts": out_w, "exercises": status, "leg_before_run": leg_work_before_runs(conn, workouts, st),
            "settings": {"leg_hours": st.leg_hours, "stall_weeks": st.stall_weeks,
                         "progress_pct": st.progress_pct, "regress_pct": st.regress_pct},
            "model": {"groups": [g for g in GROUP_ORDER if g not in ("other", "hips")], "region": REGION,
                      "recovery_hours": RECOVERY_HOURS, "session_cap": 6.0, "synergist": 0.5,
                      "target_sets": 10}}


def _weight(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Daily weight and its 7-day average (None without a scale)."""
    from ..weight import summary
    return summary(conn)


def _today(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any] | None:
    """Readiness and ranked options (None if the model fails: the rest of the page still builds)."""
    from ..readiness.today import compute
    try:
        return compute(conn, cfg)
    except Exception as exc:
        import logging
        logging.getLogger("runlab.dashboard").warning("Today tab skipped: %s", exc)
        return None


def build_dashboard(cfg: Config) -> Path:
    """Write the dashboard and return the path of index.html."""
    out_dir = cfg.data_dir / "dashboard"
    stream_dir = out_dir / "streams"
    stream_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg.db_path)
    store = FileStore(cfg.data_dir)
    try:
        runs = _runs(conn)
        stream_files = {r["id"]: r for r in conn.execute(
            "SELECT activity_id AS id, fit_sha256, stream_file FROM activities "
            "WHERE sport = 'running' AND status = 'ok'").fetchall()}
        keep: set[str] = set()
        for run in runs:
            src = stream_files.get(run["id"])
            if src is None or not src["stream_file"]:
                continue
            name = f"{run['id']}-{(src['fit_sha256'] or 'nosha')[:8]}.js"
            keep.add(name)
            target = stream_dir / name
            if not target.is_file():
                try:
                    data = downsample(store.read_stream(src["stream_file"]))
                except (OSError, ValueError, KeyError):
                    continue
                payload = _json_for_script({"id": run["id"], **data})
                target.write_text(f"window.runlabStream({payload});\n", encoding="utf-8")
            run["stream"] = f"streams/{name}"
        for old in stream_dir.glob("*.js"):
            if old.name not in keep:
                old.unlink()

        last_sync = conn.execute("SELECT MAX(finished_at) FROM sync_runs").fetchone()[0]
        data = {
            "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "last_sync": last_sync,
            "runs": runs,
            "other": _other_activities(conn),
            "zones": _zones(conn, cfg.athlete),
            "lifts": _lifts(conn, cfg),
            "today": _today(conn, cfg),
            "weight": _weight(conn),
            "nutrition": bool(cfg.fatsecret.get("env_file")),   # only whether to show the tab: food is never saved
        }
    finally:
        conn.close()

    template = resources.files(__package__).joinpath(TEMPLATE).read_text(encoding="utf-8")
    if DATA_MARKER not in template:
        raise RuntimeError("dashboard template is missing its data marker")
    html = template.replace(DATA_MARKER, _json_for_script(data), 1)
    index = out_dir / "index.html"
    tmp = index.with_name("index.html.tmp")
    tmp.write_text(html, encoding="utf-8")
    tmp.replace(index)
    return index

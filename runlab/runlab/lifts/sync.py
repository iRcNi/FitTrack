"""Lyfta sync: fetch -> parse -> store, then match workouts to Garmin sessions.

Same rules as the Garmin sync:
  * Idempotent by Lyfta workout id; a workout whose JSON is unchanged is skipped.
  * Edited workouts (sets added, weights fixed) are picked up: later syncs re-read
    the last ``overlap_days`` before the newest stored workout.
  * The raw workout JSON is stored, so parsing changes never need a re-download
    (``reparse_lifts`` rebuilds the sets table from it).

Matching: each lifting workout is linked to the Garmin strength session
(sport 'training') whose start is closest, within ``match_window_min``. That
gives the Lyfta sets a heart rate, and the Garmin session its sets.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from ..config import Config
from ..store import db
from .muscles import id_list

log = logging.getLogger("runlab.lifts")

SET_COLUMNS = ("workout_id", "exercise_index", "set_index", "exercise_id", "exercise_name", "exercise_type",
               "set_type_id", "weight", "reps", "rir", "duration_s", "distance", "is_completed",
               "record_type", "record_level", "record_value")


@dataclass
class LiftSyncResult:
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    matched: int = 0
    exercises: int = 0
    templates: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_time(value: Any) -> datetime | None:
    """Lyfta dates look like '2026-08-20T17:05:00.000Z'; naive values are taken as UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace(" ", "T").replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.strptime(value.strip()[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def parse_workout(w: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(workout row, set rows) from one Lyfta workout."""
    wid = str(w["id"])
    sets: list[dict[str, Any]] = []
    exercises = [e for e in (w.get("exercises") or []) if isinstance(e, dict)]
    for ei, ex in enumerate(exercises):
        name = _text(ex.get("excercise_name")) or _text(ex.get("exercise_name")) or _text(ex.get("name"))
        for si, s in enumerate([s for s in (ex.get("sets") or []) if isinstance(s, dict)]):
            sets.append({
                "workout_id": wid, "exercise_index": ei, "set_index": si,
                "exercise_id": _text(ex.get("exercise_id")), "exercise_name": name,
                "exercise_type": _text(ex.get("exercise_type")), "set_type_id": _text(s.get("set_type_id")),
                "weight": _num(s.get("weight")), "reps": _num(s.get("reps")), "rir": _num(s.get("rir")),
                "duration_s": _num(s.get("duration")), "distance": _num(s.get("distance")),
                "is_completed": None if s.get("is_completed") is None else int(bool(s.get("is_completed"))),
                "record_type": _text(s.get("record_type")), "record_level": _text(s.get("record_level")),
                "record_value": _text(s.get("record_value")),
            })
    performed = parse_time(w.get("workout_perform_date"))
    workout = {
        "workout_id": wid,
        "title": _text(w.get("title")),
        "performed_at_utc": db.iso(performed),
        "body_weight": _num(w.get("body_weight")),
        "total_volume": _num(w.get("total_volume")) if w.get("total_volume") is not None else _num(w.get("totalLiftedWeight")),
        "n_exercises": len(exercises),
        "n_sets": len(sets),
        "raw_json": db.dumps(w),
    }
    return workout, sets


def store_workout(conn: sqlite3.Connection, workout: dict[str, Any], sets: list[dict[str, Any]]) -> None:
    row = {**workout, "synced_at": db.now_iso()}
    cols = list(row)
    with conn:
        conn.execute(
            f"INSERT INTO lift_workouts ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
            "ON CONFLICT (workout_id) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "workout_id"),
            [row[c] for c in cols])
        conn.execute("DELETE FROM lift_sets WHERE workout_id = ?", (workout["workout_id"],))
        conn.executemany(f"INSERT INTO lift_sets ({', '.join(SET_COLUMNS)}) VALUES ({', '.join('?' for _ in SET_COLUMNS)})",
                         [[s[c] for c in SET_COLUMNS] for s in sets])


def store_exercises(conn: sqlite3.Connection, items: Iterable[dict[str, Any]]) -> int:
    rows = [(str(e["id"]), _text(e.get("name")), _text(e.get("exercise_type")),
             json.dumps(id_list(e.get("body_part_id"))), json.dumps(id_list(e.get("Target_muscles_id"))),
             json.dumps(id_list(e.get("Synergist_muscles_id"))), db.dumps(e), db.now_iso()) for e in items]
    with conn:
        conn.executemany(
            "INSERT INTO lift_exercises (exercise_id, name, exercise_type, body_part_ids, target_ids, synergist_ids, "
            "raw_json, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (exercise_id) DO UPDATE SET "
            "name = excluded.name, exercise_type = excluded.exercise_type, body_part_ids = excluded.body_part_ids, "
            "target_ids = excluded.target_ids, synergist_ids = excluded.synergist_ids, raw_json = excluded.raw_json, "
            "synced_at = excluded.synced_at", rows)
    return len(rows)


def compute_since(conn: sqlite3.Connection, overlap_days: int, override: date | None = None) -> date | None:
    if override is not None:
        return override
    latest = conn.execute("SELECT MAX(performed_at_utc) FROM lift_workouts").fetchone()[0]
    if latest is None:
        return None                                  # first sync: everything
    return (datetime.fromisoformat(latest) - timedelta(days=overlap_days)).date()


def sync_lifts(cfg: Config, client: Any, *, since: date | None = None, force: bool = False) -> LiftSyncResult:
    """``client`` has ``workouts(since) -> Iterable[dict]`` (see lyfta.LyftaClient)."""
    conn = db.connect(cfg.db_path)
    result = LiftSyncResult()
    overlap = int(cfg.lyfta.get("overlap_days", 7))
    start = compute_since(conn, overlap, since)
    cur = conn.execute("INSERT INTO lift_sync_runs (started_at, since) VALUES (?, ?)",
                       (db.now_iso(), start.isoformat() if start else None))
    conn.commit()
    run_id = cur.lastrowid
    error = None
    try:
        log.info("lyfta sync from %s", start or "the beginning")
        for w in client.workouts(start):
            wid = str(w.get("id", "?"))
            try:
                workout, sets = parse_workout(w)
                old = conn.execute("SELECT raw_json FROM lift_workouts WHERE workout_id = ?", (wid,)).fetchone()
                if old is not None and old["raw_json"] == workout["raw_json"] and not force:
                    result.unchanged += 1
                    continue
                store_workout(conn, workout, sets)
                if old is None:
                    result.new += 1
                    log.info("new      lift %s %s %s (%d sets)", wid, (workout["performed_at_utc"] or "")[:10],
                             workout["title"] or "", workout["n_sets"])
                else:
                    result.updated += 1
            except Exception as exc:          # one bad workout must not stop the rest
                result.failed += 1
                result.errors.append((wid, f"{type(exc).__name__}: {exc}"))
                log.error("failed   lift %s: %s", wid, exc)
        if hasattr(client, "exercises"):
            result.exercises = store_exercises(conn, client.exercises())
        if hasattr(client, "templates"):
            try:
                result.templates = sync_templates(conn, client)
            except Exception as exc:          # the program is a bonus: never fail the workout sync over it
                result.errors.append(("templates", f"{type(exc).__name__}: {exc}"))
                log.warning("lyfta templates failed: %s", exc)
        result.matched = match_garmin(conn, float(cfg.lyfta.get("match_window_min", 120)))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        conn.execute("UPDATE lift_sync_runs SET finished_at = ?, new = ?, updated = ?, unchanged = ?, failed = ?, "
                     "error = ? WHERE id = ?", (db.now_iso(), result.new, result.updated, result.unchanged,
                                                result.failed, error, run_id))
        conn.commit()
        conn.close()
    return result


def _template_row(data: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for e in data.get("exercises") or []:
        if not isinstance(e, dict) or e.get("exercise_id") is None:
            continue
        sets = [x for x in e.get("sets") or [] if isinstance(x, dict)]
        out.append({"exercise_id": str(e["exercise_id"]), "name": _text(e.get("excercise_name") or e.get("exercise_name")),
                    "sets": max(1, len(sets))})
    return out


def sync_templates(conn: sqlite3.Connection, client: Any) -> int:
    """Store your saved Lyfta workouts; a template is re-read only when Lyfta says it changed.

    Exercises you have never performed are not in ``/exercises``, so their muscles
    are looked up in the catalogue. Templates deleted in Lyfta are removed here.
    Returns the number of templates stored.
    """
    cards = client.templates()
    known = {r["template_id"]: r["date_updated"] for r in conn.execute("SELECT template_id, date_updated FROM lift_templates")}
    ids = set()
    for card in cards:
        tid = str(card["id"])
        ids.add(tid)
        updated = _text(card.get("date_updated"))
        if tid in known and known[tid] == updated:
            continue
        data = client.template(tid)
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO lift_templates (template_id, title, exercises_json, date_created, date_updated, "
                "raw_json, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tid, _text(card.get("title") or data.get("title")), json.dumps(_template_row(data)),
                 _text(card.get("date_created")), updated, db.dumps(data), db.now_iso()))
    gone = set(known) - ids
    if gone:
        with conn:
            conn.executemany("DELETE FROM lift_templates WHERE template_id = ?", [(g,) for g in gone])

    have = {r[0] for r in conn.execute("SELECT exercise_id FROM lift_exercises")}
    missing: dict[str, str | None] = {}
    for r in conn.execute("SELECT exercises_json FROM lift_templates"):
        for e in json.loads(r[0]):
            if e["exercise_id"] not in have:
                missing[e["exercise_id"]] = e["name"]
    found = []
    for ex_id, name in missing.items():
        try:
            item = client.find_exercise(ex_id, name) if hasattr(client, "find_exercise") else None
        except Exception as exc:
            log.warning("could not look up exercise %s %s: %s", ex_id, name, exc)
            item = None
        if item is None:
            log.warning("exercise %s (%s) not found in the Lyfta catalogue: its muscles count as 'other'", ex_id, name)
        else:
            found.append(item)
    if found:
        store_exercises(conn, found)
    return len(cards)


def reparse_lifts(conn: sqlite3.Connection) -> int:
    """Rebuild lift_sets from the stored raw JSON (after a parser change)."""
    n = 0
    for r in conn.execute("SELECT raw_json FROM lift_workouts").fetchall():
        workout, sets = parse_workout(json.loads(r["raw_json"]))
        store_workout(conn, workout, sets)
        n += 1
    return n


def match_garmin(conn: sqlite3.Connection, window_min: float) -> int:
    """Link each lifting workout to the nearest Garmin strength session. Returns matches made."""
    sessions = [(datetime.fromisoformat(r["start_time_utc"]), r["activity_id"]) for r in conn.execute(
        "SELECT activity_id, start_time_utc FROM activities WHERE sport = 'training' AND start_time_utc IS NOT NULL")]
    used: set[str] = set()
    matched = 0
    rows = conn.execute("SELECT workout_id, performed_at_utc FROM lift_workouts "
                        "WHERE performed_at_utc IS NOT NULL ORDER BY performed_at_utc").fetchall()
    updates = []
    for r in rows:
        t = datetime.fromisoformat(r["performed_at_utc"])
        best = min(((abs((s - t).total_seconds()), aid) for s, aid in sessions if aid not in used), default=None)
        if best is not None and best[0] <= window_min * 60:
            used.add(best[1])
            updates.append((best[1], round(best[0]), r["workout_id"]))
            matched += 1
        else:
            updates.append((None, None, r["workout_id"]))
    with conn:
        conn.executemany("UPDATE lift_workouts SET garmin_activity_id = ?, match_delta_s = ? WHERE workout_id = ?",
                         updates)
    return matched


def iter_sets(conn: sqlite3.Connection) -> Iterable[sqlite3.Row]:
    return conn.execute(
        "SELECT s.*, w.performed_at_utc, w.title, w.garmin_activity_id FROM lift_sets s "
        "JOIN lift_workouts w USING (workout_id) ORDER BY w.performed_at_utc, s.exercise_index, s.set_index")

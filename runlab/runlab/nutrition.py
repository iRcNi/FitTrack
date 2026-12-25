"""Food against burn and body weight, for the Nutrition tab.

* Garmin's steps and calories are stored per day (``activity_days``).
* Food comes live from FatSecret (see fatsecret.py) and is only combined in memory.
* A day counts as fully logged when it is over and has at least ``min_day_kcal``.
  Other days are shown but left out of every average: a forgotten log is not a fast.
* Garmin's active calories already include walking, so steps are never added to them.
"""
from __future__ import annotations

import logging
import math
import sqlite3
from datetime import date, timedelta
from typing import Any

from . import weight
from .config import Config, ConfigError
from .store import db

log = logging.getLogger("runlab.nutrition")

FIRST_SYNC_DAYS = 90
OVERLAP_DAYS = 2             # the last days are still changing when they are first read
CHUNK_DAYS = 28

KCAL_PER_KG = 7700           # usual energy value of 1 kg of body-weight change
MAINT_WINDOW = 28            # maintenance uses the last 4 weeks ...
MAINT_MIN_SPAN = 21          # ... once weigh-ins cover 3 of them
MAINT_MIN_WEIGH_INS = 10
MAINT_MIN_LOGGED = 0.7       # share of those days with complete food


# ---------------------------------------------------------------- Garmin steps and calories

def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_summaries(payload: Any) -> list[tuple]:
    """(day, steps, step_goal, resting, active, total) per day of a dailysummaries reply."""
    if isinstance(payload, dict):
        payload = next((v for v in payload.values() if isinstance(v, list)), [])
    out = []
    for s in payload if isinstance(payload, list) else []:
        if not isinstance(s, dict) or not isinstance(s.get("calendarDate"), str):
            continue
        steps = (s.get("movement") or {}).get("steps") or {}
        cal = s.get("calories") or {}
        row = (_num(steps.get("value")), _num(steps.get("goal")), _num(cal.get("burnedResting")),
               _num(cal.get("burnedActive")), _num(cal.get("burnedTotal")))
        if row[0] is not None or row[4] is not None:
            out.append((s["calendarDate"], *row))
    return out


def sync_activity_days(cfg: Config, fetcher: Any, today: date | None = None) -> int:
    """Fetch the days since the last stored one (first time: 90 days). Returns the days stored."""
    today = today or date.today()
    conn = db.connect(cfg.db_path)
    try:
        latest = conn.execute("SELECT MAX(day) FROM activity_days").fetchone()[0]
        start = (min(date.fromisoformat(latest), today) - timedelta(days=OVERLAP_DAYS) if latest
                 else today - timedelta(days=FIRST_SYNC_DAYS - 1))
        rows = []
        while start <= today:
            end = min(start + timedelta(days=CHUNK_DAYS - 1), today)
            rows += parse_summaries(fetcher.fetch_daily_summaries(start, end))
            start = end + timedelta(days=1)
        with conn:
            conn.executemany("INSERT OR REPLACE INTO activity_days (day, steps, step_goal, kcal_resting, kcal_active, "
                             "kcal_total, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?)", [(*r, db.now_iso()) for r in rows])
        return len(rows)
    finally:
        conn.close()


# ---------------------------------------------------------------- settings

def settings(cfg: Config) -> tuple[float, tuple[float, float]]:
    """(least kcal for a complete day, protein target range in g per kg)."""
    least = cfg.fatsecret.get("min_day_kcal", 1200)
    protein = cfg.fatsecret.get("protein_g_per_kg", [1.6, 2.2])
    if _num(least) is None or least < 0:
        raise ConfigError("[fatsecret] min_day_kcal must be a number >= 0")
    if not isinstance(protein, list) or len(protein) != 2 or any(_num(p) is None for p in protein) \
            or not 0 < protein[0] <= protein[1]:
        raise ConfigError("[fatsecret] protein_g_per_kg must be [low, high]")
    return float(least), (float(protein[0]), float(protein[1]))


# ---------------------------------------------------------------- maintenance

def _slope(points: list[tuple[int, float]]) -> tuple[float, float]:
    """Least-squares slope and its standard error."""
    n = len(points)
    mx, my = sum(x for x, _ in points) / n, sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    slope = sum((x - mx) * (y - my) for x, y in points) / sxx
    sse = sum((y - my - slope * (x - mx)) ** 2 for x, y in points)
    return slope, math.sqrt(sse / (n - 2) / sxx)


def maintenance(eaten: dict[date, float], weights: dict[date, float], burned: dict[date, float],
                today: date) -> dict[str, Any]:
    """Calories that would have kept your weight level: average eaten minus the weight trend.

    ``eaten`` holds complete days only. Either {"ready": True, "kcal", "margin", ...} or
    {"ready": False, ...} with what is still missing. ``margin`` covers the noise of the
    scale (two standard errors), not systematic food-logging errors: those shift the
    result in the same direction as your logs, which is what makes it usable as a target.
    """
    recent = {d: kg for d, kg in weights.items() if today - timedelta(days=MAINT_WINDOW) <= d <= today}
    first, last = (min(recent), max(recent)) if recent else (today, today)
    span = (last - first).days
    days = [first + timedelta(days=i) for i in range(span)]
    logged = [eaten[d] for d in days if d in eaten]
    out: dict[str, Any] = {"ready": False, "span": span, "need_span": MAINT_MIN_SPAN, "weigh_ins": len(recent),
                           "need_weigh_ins": MAINT_MIN_WEIGH_INS, "logged": len(logged),
                           "need_logged": math.ceil(MAINT_MIN_LOGGED * max(span, MAINT_MIN_SPAN))}
    if span < MAINT_MIN_SPAN or len(recent) < MAINT_MIN_WEIGH_INS or len(logged) < out["need_logged"]:
        return out
    slope, err = _slope([((d - first).days, kg) for d, kg in recent.items()])
    garmin = [burned[d] for d in days if d in burned]
    return {**out, "ready": True, "kcal": round((sum(logged) / len(logged) - slope * KCAL_PER_KG) / 10) * 10,
            "margin": math.ceil(2 * err * KCAL_PER_KG / 10) * 10, "kg_per_week": round(slope * 7, 2),
            "garmin": round(sum(garmin) / len(garmin)) if garmin else None}


# ---------------------------------------------------------------- the tab

def compute(conn: sqlite3.Connection, cfg: Config, food: dict[date, dict[str, float]],
            today: date | None = None, food_error: str | None = None) -> dict[str, Any]:
    today = today or date.today()
    least, protein = settings(cfg)
    burn = {date.fromisoformat(r["day"]): r for r in conn.execute("SELECT * FROM activity_days")}
    scale = (weight.summary(conn) or {}).get("days", [])
    weights = {date.fromisoformat(d["day"]): d["kg"] for d in scale}
    complete = {d for d, f in food.items() if d < today and f["kcal"] >= least}
    days = []
    for d in sorted(set(food) | set(burn)):
        f, b = food.get(d), burn.get(d)
        days.append({"day": d.isoformat(), "complete": d in complete, "over": d < today,
                     **{k: round(f[k], 1) if f else None for k in ("kcal", "protein", "carbs", "fat")},
                     "steps": b["steps"] if b else None, "step_goal": b["step_goal"] if b else None,
                     "burned": b["kcal_total"] if b else None, "active": b["kcal_active"] if b else None})
    kg = scale[-1]["avg"] if scale else None
    return {"days": days, "today": today.isoformat(), "food_error": food_error, "min_day_kcal": least, "kg": kg,
            "protein_per_kg": list(protein), "protein_target": [round(kg * p) for p in protein] if kg else None,
            "maintenance": maintenance({d: food[d]["kcal"] for d in complete}, weights,
                                       {d: b["kcal_total"] for d, b in burn.items() if d < today and b["kcal_total"]},
                                       today)}

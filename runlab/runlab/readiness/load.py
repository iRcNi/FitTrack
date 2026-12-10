"""Every session as a load event: per-muscle load plus a whole-body load.

* Whole-body load is Banister TRIMP: minutes x HRr x 0.64 x e^(1.92 HRr), with
  HRr = (avg HR - rest) / (max - rest) from your stored heart-rate zones. Without
  heart rate it falls back to minutes x a per-sport rate.
* Muscle load is in "set-equivalents", the unit lifting already uses (one hard
  set on a muscle = 1). Lifts: sets x intensity on target muscles, half on
  helpers. Other sports: ``muscle_scale`` x minutes^0.75 x (effort)^2 x how hard
  the sport is on muscles, spread with ``SPORT_MUSCLES``. Effort = TRIMP per
  minute / ``easy_trimp_per_min``, so pace matters more than duration (muscle
  damage does not grow linearly with time); downhill running adds eccentric load.
  Calibrated so an easy 40-minute run is ~2.5 sets on the calves, a 35-minute
  tempo ~4 and a 2-hour long run ~6-7 (a full leg day).
* Recovery speed: lifting soreness takes the muscle's full ``RECOVERY_HOURS``;
  endurance fatigue clears faster, so each session carries a ``recovery_scale``
  (easy run or swim 0.5 of the lifting time, tempo 0.65, long run 0.8).
* A Garmin strength recording matched to a Lyfta workout is not counted twice:
  the Lyfta workout (with its sets) stands for it and takes its heart rate.
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..analysis.zones import ZoneResolver
from ..lifts.analysis import StrengthSettings, load as load_lifts
from ..lifts.muscles import SPORT_MUSCLES

SYNERGIST = 0.5
DEFAULT_INTENSITY = 0.85


@dataclass(frozen=True)
class LoadSettings:
    muscle_scale: float = 0.157           # set-equivalents per minute^0.75 at easy effort, damage 1.0
    easy_trimp_per_min: float = 1.4       # TRIMP per minute of an easy run (effort 1.0)
    max_effort: float = 2.0               # cap on the effort ratio
    descent_per_100m: float = 0.35        # extra set-equivalents on quads/calves per 100 m of descent
    default_rest_hr: float = 60.0
    default_max_hr: float = 190.0
    lift_trimp_per_min: float = 1.0       # lifting without heart rate
    lift_minutes: float = 60.0            # lifting without a duration
    damage: dict[str, float] = field(default_factory=lambda: {
        "running": 1.0, "hiking": 0.8, "swimming": 0.6, "rowing": 0.6, "cycling": 0.5, "walking": 0.3})
    recovery_scale: dict[str, float] = field(default_factory=lambda: {   # share of the lifting recovery time
        "recovery": 0.5, "easy": 0.5, "unknown": 0.55, "tempo": 0.65, "threshold": 0.65, "intervals": 0.65,
        "long": 0.8, "race": 0.8, "swimming": 0.5, "cycling": 0.5, "walking": 0.4, "hiking": 0.7, "rowing": 0.6,
        "other": 0.6, "strength": 1.0})
    trimp_per_min: dict[str, float] = field(default_factory=lambda: {   # no heart rate
        "recovery": 1.1, "easy": 1.4, "long": 1.5, "tempo": 1.9, "threshold": 2.1, "intervals": 2.1, "race": 2.4,
        "running": 1.4, "unknown": 1.4, "swimming": 1.4, "cycling": 1.2, "walking": 0.5, "hiking": 1.0, "other": 1.0})

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "LoadSettings":
        raw = dict(raw or {})
        base = cls()
        kw: dict[str, Any] = {}
        for k in ("muscle_scale", "easy_trimp_per_min", "max_effort", "descent_per_100m", "default_rest_hr", "default_max_hr",
                  "lift_trimp_per_min", "lift_minutes"):
            if k in raw:
                kw[k] = float(raw[k])
        for k in ("damage", "trimp_per_min", "recovery_scale"):
            if isinstance(raw.get(k), dict):
                kw[k] = {**getattr(base, k), **{str(a): float(b) for a, b in raw[k].items()}}
        return cls(**kw)


@dataclass
class LoadEvent:
    start: datetime
    end: datetime
    sport: str                     # running / swimming / strength / cycling / ...
    label: str
    minutes: float
    trimp: float
    muscles: dict[str, float]
    kind: str = ""                 # run type for runs ("easy", "tempo", ...), template title for lifts
    hard: bool = False             # high-intensity session (tempo and up, or a heavy lift)
    source_id: str = ""
    recovery_scale: float = 1.0    # 1 = lifting recovery time; endurance work clears faster

    def as_dict(self) -> dict[str, Any]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "sport": self.sport, "label": self.label,
                "minutes": round(self.minutes, 1), "trimp": round(self.trimp, 1),
                "muscles": {g: round(v, 2) for g, v in self.muscles.items() if v >= 0.01},
                "kind": self.kind, "hard": self.hard, "id": self.source_id, "scale": self.recovery_scale}


def trimp(minutes: float, avg_hr: float | None, rest: float, max_hr: float) -> float | None:
    if not avg_hr or not minutes or max_hr <= rest:
        return None
    hrr = min(1.0, max(0.0, (avg_hr - rest) / (max_hr - rest)))
    return minutes * hrr * 0.64 * math.exp(1.92 * hrr)


def _dt(text: str) -> datetime:
    d = datetime.fromisoformat(text)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _sport(sport: str | None, sub: str | None) -> str:
    s = (sport or "other").lower()
    if s == "training" and (sub or "").lower() in ("strength_training", "generic", ""):
        return "strength"
    return s


HARD_RUNS = {"tempo", "threshold", "intervals", "race"}


def events(conn: sqlite3.Connection, athlete: dict[str, Any], readiness: dict[str, Any] | None = None,
           lyfta: dict[str, Any] | None = None, since: datetime | None = None) -> list[LoadEvent]:
    """All sessions since ``since`` (default: 42 days ago) as load events, oldest first."""
    st = LoadSettings.from_dict((readiness or {}).get("load"))
    since = since or datetime.now(timezone.utc) - timedelta(days=42)
    zones = ZoneResolver(conn, athlete)

    def hr_bounds(start_utc: str) -> tuple[float, float]:
        z = zones.for_run(start_utc) or zones.latest()
        rest = (z.resting_hr if z and z.resting_hr else None) or athlete.get("resting_hr") or st.default_rest_hr
        mx = (z.max_hr if z and z.max_hr else None) or athlete.get("max_hr") or st.default_max_hr
        return float(rest), float(mx)

    lifts = [w for w in load_lifts(conn, StrengthSettings.from_dict((lyfta or {}).get("strength")))
             if (w.when if w.when.tzinfo else w.when.replace(tzinfo=timezone.utc)) >= since]
    linked = {w.garmin_activity_id for w in lifts if w.garmin_activity_id}
    lift_starts = [w.when if w.when.tzinfo else w.when.replace(tzinfo=timezone.utc) for w in lifts]
    out: list[LoadEvent] = []

    rows = conn.execute(
        "SELECT a.activity_id, a.name, a.sport, a.sub_sport, a.start_time_utc, a.timer_s, a.elapsed_s, a.avg_hr, "
        "a.descent_m, a.has_gps, r.run_type FROM activities a LEFT JOIN run_assessments r USING (activity_id) "
        "WHERE a.status = 'ok' AND a.start_time_utc >= ? ORDER BY a.start_time_utc", (since.isoformat(),)).fetchall()
    for r in rows:
        sport = _sport(r["sport"], r["sub_sport"])
        start = _dt(r["start_time_utc"])
        if sport == "strength" and (r["activity_id"] in linked
                                    or any(abs((start - t).total_seconds()) < 3 * 3600 for t in lift_starts)):
            continue                                          # the Lyfta workout stands for it
        minutes = (r["timer_s"] or r["elapsed_s"] or 0) / 60
        if minutes <= 0:
            continue
        run_type = (r["run_type"] or "unknown") if sport == "running" else ""
        rest, mx = hr_bounds(r["start_time_utc"])
        load = trimp(minutes, r["avg_hr"], rest, mx)
        if load is None:
            rate = st.trimp_per_min.get(run_type) or st.trimp_per_min.get(sport) or st.trimp_per_min["other"]
            load = minutes * rate
        muscles: dict[str, float] = {}
        weights = SPORT_MUSCLES.get(sport)
        if weights:
            effort = min(st.max_effort, load / minutes / st.easy_trimp_per_min)
            total = st.muscle_scale * minutes ** 0.75 * effort ** 2 * st.damage.get(sport, 0.4)
            muscles = {g: total * w for g, w in weights.items()}
            if sport in ("running", "hiking") and r["has_gps"] and r["descent_m"]:
                extra = r["descent_m"] / 100 * st.descent_per_100m
                for g in ("quads", "calves"):
                    muscles[g] = muscles.get(g, 0) + extra
        label = r["name"] or sport.capitalize()
        scale = st.recovery_scale.get(run_type) if run_type else st.recovery_scale.get(sport)
        out.append(LoadEvent(start, start + timedelta(minutes=minutes), sport, label, minutes, load, muscles,
                             kind=run_type, hard=run_type in HARD_RUNS, source_id=r["activity_id"],
                             recovery_scale=scale or st.recovery_scale["other"]))

    for w, start in zip(lifts, lift_starts):
        minutes = (w.duration_s or 0) / 60 or st.lift_minutes
        rest, mx = hr_bounds(start.isoformat())
        load = trimp(minutes, w.avg_hr, rest, mx) or minutes * st.lift_trimp_per_min
        muscles: dict[str, float] = {}
        heavy = 0.0
        for e in w.exercises:
            k = e.sets * (e.intensity if e.intensity is not None else DEFAULT_INTENSITY)
            heavy = max(heavy, e.intensity or 0)
            for g in e.groups:
                muscles[g] = muscles.get(g, 0) + k
            for g in e.syn_groups or []:
                muscles[g] = muscles.get(g, 0) + k * SYNERGIST
        muscles.pop("other", None)
        out.append(LoadEvent(start, start + timedelta(minutes=minutes), "strength", w.title or "Workout", minutes,
                             load, muscles, kind=w.title or "", hard=False, source_id=w.workout_id))
    out.sort(key=lambda e: e.start)
    return out

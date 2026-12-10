"""Strength analytics from the stored Lyfta sets.

Everything is computed on the fly from lift_sets (a few thousand rows at most):

* e1RM per set (Epley: w * (1 + reps/30), sets of 1-12 reps with a load). Dumbbell
  exercises use Lyfta's per-dumbbell weight, so compare an exercise only with itself.
* Per exercise per workout: sets, volume, top set, best e1RM, change vs the previous
  session of that exercise, and whether it was a PR (beat every earlier session).
* Per workout verdict: progressed / held / regressed, from its exercises.
* Per exercise status: progressing / stalled / inactive / new.
* Weekly sets per muscle group (each set counts once for each target group).
* Leg work before runs: hours from the last leg session to each run.

Assisted exercises (machine assistance: less is harder) get no e1RM; their
progress is judged on reps at the lowest assistance instead.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .muscles import GROUP_ORDER, LEG_GROUPS, groups_for

MAX_E1RM_REPS = 12
DEFAULT_INTENSITY = 0.85      # for sessions without an e1RM (assisted, body weight)


@dataclass(frozen=True)
class StrengthSettings:
    progress_pct: float = 1.0      # best e1RM up at least this much = progressed
    regress_pct: float = 2.5       # down at least this much = regressed
    stall_weeks: float = 4.0       # no PR for this long ...
    stall_sessions: int = 3        # ... over at least this many sessions = stalled
    inactive_weeks: float = 6.0    # not done for this long = inactive
    leg_hours: float = 48.0        # a run within this many hours of leg work is flagged
    leg_min_sets: int = 3          # a session with at least this many leg sets counts as leg work

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "StrengthSettings":
        raw = dict(raw or {})
        known = {k: raw.pop(k) for k in list(raw) if k in cls.__dataclass_fields__}
        return cls(**{k: type(getattr(cls, k))(v) for k, v in known.items()})


def e1rm(weight: float | None, reps: float | None) -> float | None:
    if not weight or not reps or weight <= 0 or reps < 1 or reps > MAX_E1RM_REPS:
        return None
    return weight * (1 + reps / 30) if reps > 1 else float(weight)


def _pct(new: float | None, old: float | None) -> float | None:
    if new is None or not old:
        return None
    return (new / old - 1) * 100


@dataclass
class ExerciseSession:
    workout_id: str
    when: datetime
    exercise_id: str
    name: str
    kind: str                       # Lyfta exercise_type
    groups: list[str]
    syn_groups: list[str] = field(default_factory=list)   # helper muscles (not also a target)
    sets: int = 0
    reps: float = 0
    volume: float = 0
    best_e1rm: float | None = None
    top_weight: float | None = None
    top_reps: float | None = None
    change_pct: float | None = None  # vs previous session of this exercise
    pr: bool = False
    outcome: str = "first"           # first / progressed / held / regressed / n/a
    intensity: float = DEFAULT_INTENSITY  # best e1RM / best e1RM so far (1.0 = as heavy as ever)

    @property
    def assisted(self) -> bool:
        return self.kind == "bodyweight_assisted"


@dataclass
class Workout:
    workout_id: str
    when: datetime
    title: str | None
    garmin_activity_id: str | None
    avg_hr: float | None
    duration_s: float | None
    exercises: list[ExerciseSession] = field(default_factory=list)

    @property
    def sets(self) -> int:
        return sum(e.sets for e in self.exercises)

    @property
    def volume(self) -> float:
        return sum(e.volume for e in self.exercises)

    @property
    def prs(self) -> int:
        return sum(e.pr for e in self.exercises)

    def counts(self) -> dict[str, int]:
        out = {"progressed": 0, "held": 0, "regressed": 0}
        for e in self.exercises:
            if e.outcome in out:
                out[e.outcome] += 1
        return out

    @property
    def verdict(self) -> str:
        c = self.counts()
        if not sum(c.values()):
            return "baseline"
        if c["progressed"] > c["regressed"]:
            return "progressed"
        if c["regressed"] > c["progressed"]:
            return "regressed"
        return "held"

    @property
    def leg_sets(self) -> int:
        return sum(e.sets for e in self.exercises if LEG_GROUPS & set(e.groups))


def _duration(raw_json: str) -> float | None:
    try:
        h, m, s = (int(x) for x in str(json.loads(raw_json).get("workout_duration") or "").split(":"))
        return float(h * 3600 + m * 60 + s)
    except (ValueError, TypeError):
        return None


def _groups(entry: tuple[Any, Any] | None) -> tuple[list[str], list[str]]:
    if entry is None:
        return [], []
    targets = groups_for(entry[0])
    return targets, [g for g in groups_for(entry[1]) if g not in targets and g != "other"]


def load(conn: sqlite3.Connection, settings: StrengthSettings | None = None) -> list[Workout]:
    """Workouts oldest first, each exercise judged against its previous session."""
    settings = settings or StrengthSettings()
    catalogue = {r["exercise_id"]: (r["target_ids"], r["synergist_ids"])
                 for r in conn.execute("SELECT exercise_id, target_ids, synergist_ids FROM lift_exercises")}
    workouts: dict[str, Workout] = {}
    sessions: dict[tuple[str, int], ExerciseSession] = {}
    rows = conn.execute(
        "SELECT s.*, w.performed_at_utc, w.title, w.garmin_activity_id, w.raw_json, a.avg_hr "
        "FROM lift_sets s JOIN lift_workouts w USING (workout_id) "
        "LEFT JOIN activities a ON a.activity_id = w.garmin_activity_id "
        "WHERE w.performed_at_utc IS NOT NULL ORDER BY w.performed_at_utc, s.exercise_index, s.set_index")
    for r in rows:
        wid = r["workout_id"]
        w = workouts.get(wid)
        if w is None:
            w = workouts[wid] = Workout(wid, datetime.fromisoformat(r["performed_at_utc"]), r["title"],
                                        r["garmin_activity_id"], r["avg_hr"], _duration(r["raw_json"]))
        key = (wid, r["exercise_index"])
        s = sessions.get(key)
        if s is None:
            ex_id = r["exercise_id"] or f"name:{r['exercise_name']}"
            s = sessions[key] = ExerciseSession(wid, w.when, ex_id, r["exercise_name"] or "?",
                                                r["exercise_type"] or "weight_reps", *_groups(catalogue.get(ex_id)))
            w.exercises.append(s)
        reps = r["reps"] or 0
        if reps <= 0:
            continue                      # empty / placeholder set
        s.sets += 1
        s.reps += reps
        weight = r["weight"] or 0
        if s.assisted:
            # lowest assistance wins; at equal assistance, more reps
            if s.top_weight is None or (weight, -reps) < (s.top_weight, -(s.top_reps or 0)):
                s.top_weight, s.top_reps = weight, reps
            continue
        s.volume += weight * reps
        est = e1rm(weight, reps)
        if est is not None and (s.best_e1rm is None or est > s.best_e1rm):
            s.best_e1rm, s.top_weight, s.top_reps = est, weight, reps
    for w in workouts.values():
        w.exercises = [e for e in w.exercises if e.sets]
    _judge(sorted(workouts.values(), key=lambda w: w.when), settings)
    return sorted(workouts.values(), key=lambda w: w.when)


def _judge(workouts: list[Workout], st: StrengthSettings) -> None:
    previous: dict[str, ExerciseSession] = {}
    best: dict[str, float] = {}
    for w in workouts:
        for e in w.exercises:
            prev = previous.get(e.exercise_id)
            if e.assisted:
                if prev is not None and e.top_weight is not None and prev.top_weight is not None:
                    a, b = (e.top_weight, -(e.top_reps or 0)), (prev.top_weight, -(prev.top_reps or 0))
                    e.outcome = "progressed" if a < b else "regressed" if a > b else "held"
            elif e.best_e1rm is None:
                e.outcome = "n/a"
            elif prev is not None and prev.best_e1rm:
                e.change_pct = round(_pct(e.best_e1rm, prev.best_e1rm), 1)   # thresholds on the shown value
                e.outcome = ("progressed" if e.change_pct >= st.progress_pct else
                             "regressed" if e.change_pct <= -st.regress_pct else "held")
            if e.best_e1rm is not None:
                top = max(best.get(e.exercise_id, 0.0), e.best_e1rm)
                e.intensity = round(e.best_e1rm / top, 3)
                if e.exercise_id in best and e.best_e1rm > best[e.exercise_id] + 1e-9:
                    e.pr = True
                best[e.exercise_id] = max(best.get(e.exercise_id, 0.0), e.best_e1rm)
            previous[e.exercise_id] = e


@dataclass
class ExerciseStatus:
    exercise_id: str
    name: str
    groups: list[str]
    sessions: int
    first: date
    last: date
    best_e1rm: float | None
    last_e1rm: float | None
    last_top: str
    last_pr: date | None
    sessions_since_pr: int
    trend_pct: float | None          # last e1RM vs the session ~4 weeks earlier
    status: str                      # progressing / stalled / inactive / new / tracked


def exercise_status(workouts: list[Workout], st: StrengthSettings | None = None,
                    today: date | None = None) -> list[ExerciseStatus]:
    st = st or StrengthSettings()
    today = today or date.today()
    by_ex: dict[str, list[ExerciseSession]] = defaultdict(list)
    for w in workouts:
        for e in w.exercises:
            by_ex[e.exercise_id].append(e)
    out = []
    for ex_id, ss in by_ex.items():
        last = ss[-1]
        e1 = [s for s in ss if s.best_e1rm is not None]
        pr_dates = [s.when.date() for s in ss if s.pr]
        first_e1 = e1[0].when.date() if e1 else None
        last_pr = pr_dates[-1] if pr_dates else first_e1
        since_pr = sum(1 for s in ss if last_pr is not None and s.when.date() > last_pr)
        trend = None
        if e1:
            cutoff = e1[-1].when - timedelta(weeks=st.stall_weeks)
            older = [s for s in e1 if s.when <= cutoff]
            if older:
                trend = _pct(e1[-1].best_e1rm, older[-1].best_e1rm)
        if (today - last.when.date()).days > st.inactive_weeks * 7:
            status = "inactive"
        elif len(ss) < st.stall_sessions:
            status = "new"
        elif last.assisted or not e1:
            status = "tracked"
        elif last_pr and (today - last_pr).days <= st.stall_weeks * 7:
            status = "progressing"
        elif since_pr >= st.stall_sessions:
            status = "stalled"
        else:
            status = "tracked"
        top = (f"{_n(last.top_weight)} kg × {_n(last.top_reps)}" if last.top_weight is not None else "-")
        if last.assisted and last.top_weight is not None:
            top = f"−{_n(last.top_weight)} kg × {_n(last.top_reps)}"
        out.append(ExerciseStatus(ex_id, last.name, last.groups, len(ss), ss[0].when.date(), last.when.date(),
                                  max((s.best_e1rm for s in e1), default=None),
                                  e1[-1].best_e1rm if e1 else None, top, last_pr, since_pr, trend, status))
    order = {"stalled": 0, "progressing": 1, "tracked": 2, "new": 3, "inactive": 4}
    return sorted(out, key=lambda x: (order[x.status], -x.last.toordinal(), x.name))


def _n(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{x:.1f}".rstrip("0").rstrip(".")


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def weekly_sets(workouts: list[Workout]) -> dict[date, dict[str, int]]:
    """{monday: {group: sets}}; a set counts once for each target group of its exercise."""
    out: dict[date, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for w in workouts:
        wk = week_start(w.when.date())
        for e in w.exercises:
            for g in e.groups or ["other"]:
                out[wk][g] += e.sets
    return {k: dict(v) for k, v in sorted(out.items())}


def groups_present(weeks: dict[date, dict[str, int]]) -> list[str]:
    seen = {g for v in weeks.values() for g in v}
    return [g for g in GROUP_ORDER if g in seen]


def leg_work_before_runs(conn: sqlite3.Connection, workouts: list[Workout],
                         st: StrengthSettings | None = None) -> dict[str, float]:
    """{run activity_id: hours since the last leg session ended} for runs within ``leg_hours``."""
    st = st or StrengthSettings()
    legs = [w.when + timedelta(seconds=w.duration_s or 0) for w in workouts if w.leg_sets >= st.leg_min_sets]
    if not legs:
        return {}
    out = {}
    for r in conn.execute("SELECT activity_id, start_time_utc FROM activities "
                          "WHERE sport = 'running' AND status = 'ok' AND start_time_utc IS NOT NULL"):
        start = datetime.fromisoformat(r["start_time_utc"])
        gaps = [(start - t).total_seconds() / 3600 for t in legs if t <= start]
        if gaps and min(gaps) <= st.leg_hours:
            out[r["activity_id"]] = round(min(gaps), 1)
    return out

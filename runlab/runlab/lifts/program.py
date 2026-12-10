"""Your lifting program: saved Lyfta workouts as per-muscle load profiles.

A template's profile is the sets it plans per muscle group, counted the same way
as performed workouts: 1 per set for each target group, ``SYNERGIST`` for each
helper group. Which templates count as "the program":

* ``[plan] templates = ["Full Body*", "Upper A"]`` in config.toml (title globs), or
* by default: templates performed in the last ``recent_weeks`` weeks, plus ones
  created in the last ``new_days`` days that you have not done yet (a new program).
"""
from __future__ import annotations

import fnmatch
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .muscles import GROUP_ORDER, LEG_GROUPS, groups_for

SYNERGIST = 0.5
RECENT_WEEKS = 6
NEW_DAYS = 30


@dataclass
class Template:
    template_id: str
    title: str
    exercises: list[dict[str, Any]]
    created: date | None
    profile: dict[str, float] = field(default_factory=dict)    # group -> planned set-equivalents
    sets: int = 0
    last_done: date | None = None
    unknown: list[str] = field(default_factory=list)            # exercises without muscle data

    @property
    def leg_sets(self) -> float:
        return sum(v for g, v in self.profile.items() if g in LEG_GROUPS)


def _day(text: Any) -> date | None:
    try:
        return datetime.fromisoformat(str(text).replace(" ", "T")[:19]).date()
    except (TypeError, ValueError):
        return None


def load_templates(conn: sqlite3.Connection) -> list[Template]:
    catalogue = {r["exercise_id"]: (r["target_ids"], r["synergist_ids"])
                 for r in conn.execute("SELECT exercise_id, target_ids, synergist_ids FROM lift_exercises")}
    last = {r["title"]: _day(r["last"]) for r in conn.execute(
        "SELECT title, MAX(performed_at_utc) AS last FROM lift_workouts GROUP BY title")}
    out = []
    for r in conn.execute("SELECT * FROM lift_templates ORDER BY title"):
        t = Template(r["template_id"], r["title"] or "Workout", json.loads(r["exercises_json"]), _day(r["date_created"]),
                     last_done=last.get(r["title"]))
        prof: dict[str, float] = {}
        for e in t.exercises:
            entry = catalogue.get(e["exercise_id"])
            t.sets += e["sets"]
            if entry is None:
                t.unknown.append(e["name"] or e["exercise_id"])
                continue
            targets = groups_for(entry[0])
            for g in targets:
                prof[g] = prof.get(g, 0) + e["sets"]
            for g in groups_for(entry[1]):
                if g not in targets and g != "other":
                    prof[g] = prof.get(g, 0) + e["sets"] * SYNERGIST
        t.profile = {g: round(prof[g], 2) for g in GROUP_ORDER if g in prof}
        out.append(t)
    return out


def active_templates(templates: list[Template], plan: dict[str, Any] | None, today: date) -> list[Template]:
    """The templates you currently choose from (see module docstring)."""
    plan = plan or {}
    patterns = plan.get("templates")
    if patterns:
        if isinstance(patterns, str):
            patterns = [patterns]
        return [t for t in templates if any(fnmatch.fnmatch(t.title.lower(), str(p).lower()) for p in patterns)]
    recent = today - timedelta(weeks=float(plan.get("recent_weeks", RECENT_WEEKS)))
    new = today - timedelta(days=float(plan.get("new_days", NEW_DAYS)))
    return [t for t in templates
            if (t.last_done and t.last_done >= recent) or (not t.last_done and t.created and t.created >= new)]

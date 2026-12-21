"""The week ahead: which sport to do each day, today included, rebuilt on every refresh.

The planner reuses the Today model (muscle recovery, body state, hard-run spacing) and
simulates the next ``DAYS`` days. Each day it tries every option the Today list has (your
lifting program, easy / quality / long run, swim, rest), adds the chosen session to the
history as if done, and moves on, so a session's cost shows up in the days after it.
A beam search keeps the best partial weeks and returns the best full one.

What a week is worth (``WeekSettings``, ``[plan.week]`` in config.toml):

* targets: sessions a week of each kind (default, equal hybrid: every lift in the
  program once, a long run, a quality run and an easy run). A session toward a target
  is worth 1 (an easy run 0.8, a swim 0.6); extra easy runs and swims are worth a little,
  so free days are filled with easy aerobic work; a lift beyond the target is worth nothing.
* status: go counts in full, caution at 0.4; a session the model says to wait for is
  never planned.
* limits: at most ``days`` training days in the 7, one session a day, and a session
  longer than ``minutes`` (the long run) only on ``long_days``.
* lifts follow your rotation: the one done longest ago comes first.

Today uses last night's sleep and HRV; later days are judged as a normal night, since
they are not known yet (one reason the plan is rebuilt every time).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from ..lifts.program import Template
from .load import HARD_RUNS, LoadEvent, LoadSettings
from .today import GOOD, OK, Option, as_session, body_state, rank, usual_minutes

DAYS = 7
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
VALUE = {"lift": 1.0, "run:long": 1.0, "run:quality": 1.0, "run:easy": 0.8, "swim": 0.6}
EXTRA = {"run:easy": 0.3, "swim": 0.35}               # beyond the target: easy aerobic filler
STATUS_FACTOR = {GOOD: 1.0, OK: 0.4}
ROTATION_BONUS = 0.15
LATE_HOUR = 21                                        # after this, today is left to rest
TARGET_KEY = {"lift": "lift", "run:long": "long", "run:quality": "quality", "run:easy": "easy", "swim": "swim"}


@dataclass(frozen=True)
class WeekSettings:
    days: int = 6                                    # training days in 7
    minutes: float = 75                              # time you have on a normal day
    long_days: tuple[int, ...] = (5, 6)              # weekdays (0 = Monday) with time for a long run
    targets: dict[str, int] = field(default_factory=lambda: {"lift": 3, "long": 1, "quality": 1, "easy": 1, "swim": 0})
    beam: int = 40

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "WeekSettings":
        raw = dict(raw or {})
        base = cls()
        kw: dict[str, Any] = {}
        if "days" in raw:
            kw["days"] = max(0, min(DAYS, int(raw["days"])))
        if "minutes" in raw:
            kw["minutes"] = float(raw["minutes"])
        if "long_days" in raw:
            days = raw["long_days"]
            days = [days] if isinstance(days, str) else list(days)
            kw["long_days"] = tuple(sorted({WEEKDAYS.index(str(d).lower()[:3]) for d in days
                                            if str(d).lower()[:3] in WEEKDAYS}))
        if isinstance(raw.get("targets"), dict):
            kw["targets"] = {**base.targets, **{str(k): max(0, int(v)) for k, v in raw["targets"].items()}}
        if "beam" in raw:
            kw["beam"] = max(1, int(raw["beam"]))
        return cls(**kw)


@dataclass
class Planned:
    option: Option
    at: datetime


@dataclass
class _State:
    score: float
    days: list[list[Planned]]
    events: list[LoadEvent]
    counts: dict[str, int]
    uses: dict[str, int]                             # template key -> times planned
    rotation: int                                    # next lift in rotation order
    training_days: int

    def key(self) -> tuple:
        last = tuple(tuple(p.option.key for p in d) for d in self.days[-2:])
        return last, tuple(sorted(self.counts.items())), tuple(sorted(self.uses.items())), self.training_days


def _kind_of(e: LoadEvent, templates: list[Template]) -> str | None:
    """The option key a done session stands for."""
    if e.sport == "strength":
        t = next((t for t in templates if t.title == e.kind), None)
        return f"tpl:{t.template_id}" if t else "lift"
    if e.sport == "running":
        return "run:long" if e.kind in ("long", "race") else "run:quality" if e.kind in HARD_RUNS or e.hard else "run:easy"
    if e.sport == "swimming":
        return "swim"
    return None


def _target(key: str) -> str:
    return "lift" if key.startswith("tpl:") or key == "lift" else TARGET_KEY.get(key, key)


def _value(opt: Option, st: _State, ws: WeekSettings, order: list[str]) -> float | None:
    """What planning ``opt`` adds to the week (None = not allowed)."""
    if opt.status not in STATUS_FACTOR:
        return None
    t = _target(opt.key)
    have, want = st.counts.get(t, 0), ws.targets.get(t, 0)
    if opt.kind == "lift":
        least = min((st.uses.get(k, 0) for k in order), default=0)
        if have >= want or st.uses.get(opt.key, 0) > least:      # each template once before any repeats
            return None
        v = VALUE["lift"] + (ROTATION_BONUS if order and order[st.rotation % len(order)] == opt.key else 0.0)
    elif have < want:
        v = VALUE.get(opt.key, 0.5)
    else:
        v = EXTRA.get(opt.key)
        if v is None:
            return None
    return v * STATUS_FACTOR[opt.status] + 0.01 * opt.score       # the Today score breaks ties


def _add(st: _State, picks: list[Planned], gain: float, sessions: list[LoadEvent], order: list[str]) -> _State:
    counts, uses, rotation = dict(st.counts), dict(st.uses), st.rotation
    for p in picks:
        t = _target(p.option.key)
        counts[t] = counts.get(t, 0) + 1
        if p.option.kind == "lift":
            uses[p.option.key] = uses.get(p.option.key, 0) + 1
            if order and p.option.key in order:
                rotation = order.index(p.option.key) + 1
    return _State(st.score + gain, st.days + [picks], st.events + sessions, counts, uses, rotation,
                  st.training_days + (1 if picks else 0))


def _ranked(events, wellness, templates, at, lst, body) -> dict[str, Option]:
    return {o.key: o for o in rank(events, wellness, templates, at, lst, body)[1]}


def plan_week(events: list[LoadEvent], wellness: list[dict[str, Any]], templates: list[Template], now: datetime,
              first_at: datetime, ws: WeekSettings | None = None, lst: LoadSettings | None = None) -> dict[str, Any]:
    """The best week from today, as plain data (see module docstring)."""
    ws, lst = ws or WeekSettings(), lst or LoadSettings()
    local = now.astimezone()
    today = local.date()
    usual = usual_minutes(events, now)
    order = [f"tpl:{t.template_id}" for t in sorted(templates, key=lambda t: (t.last_done or date.min, t.title))]

    # what is already done today counts toward the week
    done_today = [e for e in events if e.start.astimezone().date() == today and e.end <= now]
    start = _State(0.0, [], list(events), {}, {}, 0, 0)
    for e in done_today:
        k = _kind_of(e, templates)
        if k:
            start.counts[_target(k)] = start.counts.get(_target(k), 0) + 1
            if k.startswith("tpl:"):
                start.uses[k] = start.uses.get(k, 0) + 1
                start.rotation = order.index(k) + 1 if k in order else start.rotation
    if done_today:
        start.training_days = 1
    today_closed = bool(done_today) or local.hour >= LATE_HOUR

    beam = [start]
    for i in range(DAYS):
        day = today + timedelta(days=i)
        at = first_at if i == 0 else datetime.combine(day, time(usual // 60 % 24, usual % 60), local.tzinfo)
        nxt: list[_State] = []
        for st in beam:
            body = body_state(wellness, st.events, at)
            if i == 0 and today_closed:
                nxt.append(_add(st, [], 0.0, [], order))
                continue
            nxt.append(_add(st, [], 0.0, [], order))                                  # rest
            if st.training_days >= ws.days:
                continue
            for o in _ranked(st.events, wellness, templates, at, lst, body).values():
                if o.kind == "rest" or (o.minutes > ws.minutes and day.weekday() not in ws.long_days):
                    continue
                v = _value(o, st, ws, order)
                if v is None:
                    continue
                sim = as_session(o, at, lst)
                nxt.append(_add(st, [Planned(o, at)], v, [sim], order))
        # keep the best of each distinct situation, then the most promising: what is planned so
        # far plus what the days left could still add (else saving a session for later never wins)
        best: dict[tuple, _State] = {}
        for s in nxt:
            k = s.key()
            if k not in best or s.score > best[k].score:
                best[k] = s
        left = [today + timedelta(days=j) for j in range(i + 1, DAYS)]
        beam = sorted(best.values(), key=lambda s: -(s.score + _potential(s, left, ws)))[:ws.beam]

    win = max(beam, key=lambda s: s.score)
    return _as_data(win, done_today, today, ws, templates, order, now)


def _potential(st: _State, left: list[date], ws: WeekSettings) -> float:
    """Most the days left could still add: the unmet targets, one per training day still free."""
    slots = min(len(left), ws.days - st.training_days)
    if slots <= 0:
        return 0.0
    values = []
    for t, want in ws.targets.items():
        if t == "long" and not any(d.weekday() in ws.long_days for d in left):
            continue
        v = {"lift": VALUE["lift"] + ROTATION_BONUS, "long": VALUE["run:long"], "quality": VALUE["run:quality"],
             "easy": VALUE["run:easy"], "swim": VALUE["swim"]}.get(t, 0.5)
        values += [v] * max(0, want - st.counts.get(t, 0))
    values += [max(EXTRA.values())] * slots                                 # filler for spare days
    return sum(sorted(values, reverse=True)[:slots])


def _session(p: Planned) -> dict[str, Any]:
    o = p.option
    return {"key": o.key, "title": o.title, "kind": o.kind, "intensity": o.intensity, "status": o.status,
            "minutes": o.minutes, "at": p.at.isoformat(),
            "why": o.reasons + o.notes}


def _done(e: LoadEvent, templates: list[Template]) -> dict[str, Any]:
    k = _kind_of(e, templates) or e.sport
    return {"key": k, "title": e.label if e.sport != "running" else
            {"run:long": "Long run", "run:quality": "Quality run", "run:easy": "Easy run"}[k],
            "kind": {"strength": "lift", "running": "run", "swimming": "swim"}.get(e.sport, e.sport),
            "minutes": round(e.minutes)}


def _as_data(win: _State, done_today: list[LoadEvent], today: date, ws: WeekSettings, templates: list[Template],
             order: list[str], now: datetime) -> dict[str, Any]:
    days = []
    for i, picks in enumerate(win.days):
        d = today + timedelta(days=i)
        done = [_done(e, templates) for e in done_today] if i == 0 else []
        why = None
        if not picks and not done:
            why = ("too late today: rest" if i == 0 and now.astimezone().hour >= LATE_HOUR
                   else "rest day: you train " + str(ws.days) + " days a week" if win.training_days >= ws.days
                   else "nothing worth doing fits this day")
        days.append({"date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()], "done": done,
                     "sessions": [_session(p) for p in picks], "rest": not picks and not done, "why": why,
                     "long_day": d.weekday() in ws.long_days})
    names = {"lift": "lift", "long": "long run", "quality": "quality run", "easy": "easy run", "swim": "swim"}
    missing = [f"{names.get(k, k)}" + (f" ×{want - win.counts.get(k, 0)}" if want - win.counts.get(k, 0) > 1 else "")
               for k, want in ws.targets.items() if win.counts.get(k, 0) < want]
    minutes = sum(s["minutes"] for d in days for s in d["sessions"]) + sum(x["minutes"] for x in days[0]["done"])
    return {"days": days, "counts": win.counts, "minutes": round(minutes), "missing": missing,
            "settings": {"days": ws.days, "minutes": ws.minutes, "long_days": [WEEKDAYS[d] for d in ws.long_days],
                         "targets": ws.targets},
            "rotation": [next(t.title for t in templates if f"tpl:{t.template_id}" == k) for k in order]}

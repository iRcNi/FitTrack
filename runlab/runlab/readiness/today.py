"""What fits now: muscle recovery, whole-body state and a ranked list of options.

Muscles: each load event leaves fatigue that fades exponentially and is down to
10 % after the muscle's ``RECOVERY_HOURS``. Recovered % = 1 - fatigue / one hard
session (``session_cap`` set-equivalents), as on the Strength tab.

Body: last night's sleep vs need, HRV vs your normal band, resting HR vs its
7-day average, morning Body Battery and the last 3 days of training load vs your
usual. Each gives points; the total says fresh / normal / tired / run down, which
caps how hard today should be. Inputs that are missing are simply left out.

Options: your active Lyfta workouts plus easy run, quality run, long run, swim and
rest. Each is judged on
  can      - are the muscles it works hardest recovered?
  should   - does its intensity fit the body state?
  due      - muscles under their weekly set target, days since you last did it.

The day is judged as a whole, at your usual training time (the median start time of
your recent sessions), or now if that has passed. For each option the session is
then simulated: what it would rule out later the same day and tomorrow (options that
would drop from go to caution, or to wait), so you can see the cost of a choice.
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from ..lifts.muscles import GROUP_ORDER, LEG_GROUPS, RECOVERY_HOURS, REGION, SPORT_MUSCLES
from ..lifts.program import Template, active_templates, load_templates
from ..wellness import recent as recent_wellness
from .load import LoadEvent, LoadSettings, events as load_events

GROUPS = [g for g in GROUP_ORDER if g not in ("other", "hips")]
SESSION_CAP = 6.0
TARGET_SETS = 10.0
GOOD, OK, BAD = "go", "caution", "wait"
# (weighted recovery %, prime mover %) below which an option is wait / caution, by intensity:
# easy aerobic work is fine on somewhat tired muscles, hard sessions need them fresh.
CAN_LIMITS = {"easy": ((35, 30), (60, 50)), "moderate": ((60, 45), (80, 65)), "hard": ((70, 55), (85, 70))}
ORDER = {GOOD: 0, OK: 1, BAD: 2}
INTENSITY_OK = {"fresh": {"easy", "moderate", "hard"}, "normal": {"easy", "moderate", "hard"},
                "tired": {"easy", "moderate"}, "run down": {"easy"}}


def tau(group: str) -> float:
    return RECOVERY_HOURS.get(group, 48) / math.log(10)


def _left(e: LoadEvent, g: str, at: datetime) -> float:
    hours = (at - e.end).total_seconds() / 3600
    return 0.0 if hours < 0 else e.muscles.get(g, 0) * math.exp(-hours / (tau(g) * e.recovery_scale))


def fatigue(events: list[LoadEvent], at: datetime) -> dict[str, float]:
    out: dict[str, float] = {}
    for e in events:
        if e.end > at:
            continue
        for g in e.muscles:
            out[g] = out.get(g, 0) + _left(e, g, at)
    return out


def recovered_pct(f: float) -> float:
    return max(0.0, min(100.0, 100 * (1 - f / SESSION_CAP)))


def hours_until(events: list[LoadEvent], group: str, at: datetime, pct: float) -> float:
    """Hours from ``at`` until ``group`` is ``pct`` % recovered (sessions fade at different speeds)."""
    limit = SESSION_CAP * (1 - pct / 100)
    past = [e for e in events if e.end <= at and e.muscles.get(group)]
    for h in range(0, 24 * 14):
        if sum(_left(e, group, at + timedelta(hours=h)) for e in past) <= limit:
            return float(h)
    return 24.0 * 14


@dataclass
class MuscleState:
    group: str
    pct: float
    ready_in: float               # hours to 90 %
    state: str                    # ready / recovering / fatigued
    main_source: str | None


def muscle_states(events: list[LoadEvent], at: datetime) -> list[MuscleState]:
    fat = fatigue(events, at)
    out = []
    for g in GROUPS:
        f = fat.get(g, 0.0)
        pct = recovered_pct(f)
        src = max(((_left(e, g, at), e.label) for e in events if e.end <= at and e.muscles.get(g)), default=(0, None))
        out.append(MuscleState(g, round(pct), round(hours_until(events, g, at, 90), 1),
                               "ready" if pct >= 90 else "recovering" if pct >= 60 else "fatigued",
                               src[1] if src[0] > 0.3 else None))
    return out


# ------------------------------------------------------------------ body state

@dataclass
class Signal:
    name: str
    points: int                   # -2 .. +1
    text: str


@dataclass
class BodyState:
    state: str                    # fresh / normal / tired / run down
    points: int
    signals: list[Signal]
    day: str | None               # wellness day used (None = no data for that morning)


def _local_day(at: datetime) -> date:
    return at.astimezone().date()


def body_state(wellness: list[dict[str, Any]], events: list[LoadEvent], at: datetime) -> BodyState:
    signals: list[Signal] = []
    day = _local_day(at)
    w = next((r for r in wellness if r["day"] == day.isoformat()), None)
    if w is None and day > _local_day(datetime.now(timezone.utc)):
        signals.append(Signal("Sleep", 0, "not known yet: check again that morning"))
    if w:
        if w.get("sleep_s"):
            need = w.get("sleep_need_s") or 8 * 3600
            ratio = w["sleep_s"] / need
            p = -2 if ratio < 0.7 else -1 if ratio < 0.85 else 1 if ratio >= 0.95 else 0
            score = f", score {w['sleep_score']:.0f}" if w.get("sleep_score") else ""
            signals.append(Signal("Sleep", p, f"{w['sleep_s'] / 3600:.1f} h of {need / 3600:.1f} h needed{score}"))
        if w.get("hrv_night") and w.get("hrv_low") and w.get("hrv_high"):
            v, lo, hi = w["hrv_night"], w["hrv_low"], w["hrv_high"]
            p = -2 if v < lo - 3 else -1 if v < lo else 0
            where = "below" if v < lo else "above" if v > hi else "inside"
            signals.append(Signal("HRV", p, f"{v:.0f} ms, {where} your normal {lo:.0f}–{hi:.0f}"))
        if w.get("rhr") and w.get("rhr_7d"):
            d = w["rhr"] - w["rhr_7d"]
            p = -2 if d >= 8 else -1 if d >= 4 else 1 if d <= -3 else 0
            signals.append(Signal("Resting HR", p, f"{w['rhr']:.0f} bpm ({d:+.0f} vs 7-day {w['rhr_7d']:.0f})"))
        if w.get("bb_high") is not None:
            b = w["bb_high"]
            p = -2 if b < 25 else -1 if b < 45 else 1 if b >= 75 else 0
            signals.append(Signal("Body Battery", p, f"charged to {b:.0f} overnight"))
    acute = sum(e.trimp for e in events if timedelta(0) <= at - e.end <= timedelta(days=3))
    chronic = sum(e.trimp for e in events if timedelta(0) <= at - e.end <= timedelta(days=28)) / 28 * 3
    if chronic > 0:
        r = acute / chronic
        p = -2 if r >= 2 else -1 if r >= 1.4 else 1 if r <= 0.5 else 0
        signals.append(Signal("Training load", p, f"last 3 days {r:.1f}x your usual"))
    pts = sum(s.points for s in signals)
    worst = min((s.points for s in signals if s.name in ("Sleep", "HRV")), default=0)
    state = ("run down" if pts <= -4 or (worst <= -2 and pts <= -3) else "tired" if pts <= -2
             else "fresh" if pts >= 2 else "normal")
    return BodyState(state, pts, signals, w["day"] if w else None)


# ------------------------------------------------------------------ options

@dataclass
class Option:
    key: str
    title: str
    kind: str                     # lift / run / swim / rest
    intensity: str                # easy / moderate / hard
    profile: dict[str, float]
    minutes: float
    status: str = GOOD
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    better_in: float | None = None    # hours until it turns go
    notes: list[str] = field(default_factory=list)
    rules_out_today: list[dict[str, str]] = field(default_factory=list)      # [{title, status}] it would worsen
    rules_out_tomorrow: list[dict[str, str]] = field(default_factory=list)


def sport_profile(sport: str, minutes: float, effort: float, st: LoadSettings) -> dict[str, float]:
    total = st.muscle_scale * minutes ** 0.75 * effort ** 2 * st.damage.get(sport, 0.4)
    return {g: round(total * w, 2) for g, w in SPORT_MUSCLES.get(sport, {}).items()}


def candidate_options(templates: list[Template], st: LoadSettings) -> list[Option]:
    out = []
    for t in templates:
        heavy_legs = _leg_peak(t.profile) >= 5          # a real leg day, not a few assistance sets
        out.append(Option(f"tpl:{t.template_id}", t.title, "lift", "hard" if heavy_legs else "moderate",
                          dict(t.profile), 60.0))
    out += [
        Option("run:easy", "Easy run", "run", "easy", sport_profile("running", 45, 1.0, st), 45),
        Option("run:quality", "Quality run (tempo / intervals)", "run", "hard", sport_profile("running", 40, 1.35, st), 40),
        Option("run:long", "Long run", "run", "hard", sport_profile("running", 100, 1.05, st), 100),
        Option("swim", "Swim", "swim", "moderate", sport_profile("swimming", 45, 1.0, st), 45),
        Option("rest", "Rest or mobility", "rest", "easy", {}, 30),
    ]
    return out


def _main(profile: dict[str, float], share: float = 0.4) -> list[str]:
    """Muscles carrying at least ``share`` of the busiest muscle's load."""
    if not profile:
        return []
    top = max(profile.values())
    return [g for g, v in profile.items() if v >= share * top and g in GROUPS]


def _leg_peak(profile: dict[str, float]) -> float:
    return max((v for g, v in profile.items() if g in LEG_GROUPS), default=0.0)


def _days_since(events: list[LoadEvent], at: datetime, pred) -> float | None:
    last = max((e.end for e in events if e.end <= at and pred(e)), default=None)
    return (at - last).total_seconds() / 86400 if last else None


def judge(opt: Option, fat: dict[str, float], body: BodyState, events: list[LoadEvent], at: datetime,
          week_sets: dict[str, float], template: Template | None) -> Option:
    # can: recovery of its muscles, weighted by how much it loads each; the prime movers can block it
    main = _main(opt.profile)
    prime = _main(opt.profile, 0.7)
    can = GOOD
    if main:
        load = {g: opt.profile[g] for g in main}
        weighted = sum(load[g] * recovered_pct(fat.get(g, 0)) for g in main) / sum(load.values())
        pcts = {g: recovered_pct(fat.get(g, 0)) for g in prime}
        worst = min(pcts, key=pcts.get)
        (wait_w, wait_p), (ok_w, ok_p) = CAN_LIMITS[opt.intensity]
        if weighted < wait_w or pcts[worst] < wait_p:
            can = BAD
        elif weighted < ok_w or pcts[worst] < ok_p:
            can = OK
        if can != GOOD:
            low = sorted((g for g in main if recovered_pct(fat.get(g, 0)) < 80), key=lambda g: recovered_pct(fat.get(g, 0)))
            opt.reasons.append(", ".join(f"{g} {recovered_pct(fat.get(g, 0)):.0f} %" for g in low[:3]) + " recovered")
            opt.better_in = float(max([hours_until(events, g, at, ok_p) for g in prime]
                                      + [hours_until(events, g, at, ok_w) for g in low[:3]]))
        else:
            opt.reasons.append(f"its muscles are {weighted:.0f} % recovered")
    # should: intensity vs body state
    should = GOOD
    if opt.intensity not in INTENSITY_OK[body.state]:
        should = BAD if body.state == "run down" and opt.intensity == "hard" else OK
        opt.reasons.append(f"body is {body.state}: keep it {'easy' if body.state == 'run down' else 'moderate'}")
    # back-to-back hard runs
    if opt.key in ("run:quality", "run:long"):
        d = _days_since(events, at, lambda e: e.sport == "running" and e.hard or e.kind == "long")
        if d is not None and d < 2:
            should = max(should, OK, key=ORDER.get)
            opt.reasons.append(f"last hard run {d * 24:.0f} h ago")
        legs = _days_since(events, at, lambda e: e.sport == "strength" and _leg_peak(e.muscles) >= 5)
        if legs is not None and legs < 2:
            should = max(should, OK, key=ORDER.get)
            opt.reasons.append(f"leg lifting {legs * 24:.0f} h ago")
    opt.status = max(can, should, key=ORDER.get)

    # due: weekly set deficits on its muscles, and time since you last did it
    due = 0.0
    if opt.kind == "lift" and main:
        deficit = sum(max(0.0, TARGET_SETS - week_sets.get(g, 0)) for g in main) / (TARGET_SETS * len(main))
        due += deficit
        if template is not None:
            if template.last_done is None:
                due += 0.3
                opt.notes.append("new in your program, not done yet")
            else:
                days = (_local_day(at) - template.last_done).days
                due += min(0.4, days / 14)
                opt.notes.append(f"last done {days} day{'s' if days != 1 else ''} ago")
    elif opt.kind in ("run", "swim"):
        pred = {"run:easy": lambda e: e.sport == "running",
                "run:quality": lambda e: e.sport == "running" and e.hard,
                "run:long": lambda e: e.sport == "running" and e.kind == "long",
                "swim": lambda e: e.sport == "swimming"}[opt.key]
        d = _days_since(events, at, pred)
        typical = {"run:easy": 2, "run:quality": 6, "run:long": 7, "swim": 7}[opt.key]
        due = 1.0 if d is None else min(1.0, d / typical / 2)
        opt.notes.append("not done in the last 6 weeks" if d is None else f"last one {d:.0f} day{'s' if round(d) != 1 else ''} ago")
    if opt.key == "rest":
        opt.reasons.append("always fits")
        due = {"run down": 1.6, "tired": 0.3}.get(body.state, 0.0)

    opt.score = round({GOOD: 2.0, OK: 1.0, BAD: 0.0}[opt.status] + min(1.5, due), 2)
    return opt


def week_sets(events: list[LoadEvent], at: datetime) -> dict[str, float]:
    local = at.astimezone()
    monday = datetime.combine(local.date() - timedelta(days=local.weekday()), time(0), local.tzinfo)
    out: dict[str, float] = {}
    for e in events:
        if e.sport == "strength" and monday <= e.start <= at:
            for g, v in e.muscles.items():
                out[g] = out.get(g, 0) + v
    return out


@dataclass
class Today:
    at: datetime
    body: BodyState
    muscles: list[MuscleState]
    options: list[Option]


def rank(events: list[LoadEvent], wellness: list[dict[str, Any]], templates: list[Template], at: datetime,
         st: LoadSettings, body: BodyState | None = None) -> tuple[BodyState, list[Option]]:
    fat = fatigue(events, at)
    body = body or body_state(wellness, events, at)
    sets = week_sets(events, at)
    by_key = {f"tpl:{t.template_id}": t for t in templates}
    opts = [judge(o, fat, body, events, at, sets, by_key.get(o.key)) for o in candidate_options(templates, st)]
    opts.sort(key=lambda o: (-o.score, ORDER[o.status], o.title))
    return body, opts


RUN_SIM = {"run:easy": ("easy", 1.0, False), "run:quality": ("tempo", 1.35, True), "run:long": ("long", 1.05, False)}
SAME_DAY_GAP = timedelta(hours=2)


def as_session(opt: Option, at: datetime, st: LoadSettings) -> LoadEvent | None:
    """The option as if done at ``at`` (None for rest)."""
    if opt.kind == "rest":
        return None
    end = at + timedelta(minutes=opt.minutes)
    if opt.kind == "lift":
        return LoadEvent(at, end, "strength", opt.title, opt.minutes, opt.minutes * 0.5, dict(opt.profile), kind=opt.title)
    if opt.kind == "swim":
        return LoadEvent(at, end, "swimming", opt.title, opt.minutes, opt.minutes * st.easy_trimp_per_min,
                         dict(opt.profile), kind="", recovery_scale=st.recovery_scale["swimming"])
    kind, effort, hard = RUN_SIM[opt.key]
    return LoadEvent(at, end, "running", opt.title, opt.minutes, opt.minutes * st.easy_trimp_per_min * effort,
                     dict(opt.profile), kind=kind, hard=hard, recovery_scale=st.recovery_scale[kind])


def _worsened(before: list[Option], after: list[Option], done: Option, same_day: bool) -> list[dict[str, str]]:
    """Options the session would push down a level (a second run or lift the same day is not an option)."""
    was = {o.key: o.status for o in before}
    return [{"title": o.title, "status": o.status} for o in after
            if o.key not in (done.key, "rest") and not (same_day and o.kind == done.kind)
            and ORDER[o.status] > ORDER[was.get(o.key, GOOD)]]


def assess(events: list[LoadEvent], wellness: list[dict[str, Any]], templates: list[Template], at: datetime,
           st: LoadSettings | None = None) -> Today:
    st = st or LoadSettings()
    body, opts = rank(events, wellness, templates, at, st)
    # Knock-on effects come from muscles and hard-run spacing; the body state is held as it is
    # (sleep and HRV do not change because of one session, and tomorrow's are not known yet).
    tomorrow = at + timedelta(days=1)
    body_tomorrow = body_state(wellness, events, tomorrow)
    later: dict[timedelta, list[Option]] = {}
    _, base_tomorrow = rank(events, wellness, templates, tomorrow, st, body_tomorrow)
    for o in opts:
        sim = as_session(o, at, st)
        if sim is None:
            continue
        gap = timedelta(minutes=o.minutes) + SAME_DAY_GAP
        if gap not in later:
            later[gap] = rank(events, wellness, templates, at + gap, st, body)[1]
        _, after_today = rank(events + [sim], wellness, templates, at + gap, st, body)
        _, after_tomorrow = rank(events + [sim], wellness, templates, tomorrow, st, body_tomorrow)
        o.rules_out_today = _worsened(later[gap], after_today, o, same_day=True)
        o.rules_out_tomorrow = _worsened(base_tomorrow, after_tomorrow, o, same_day=False)
    return Today(at, body, muscle_states(events, at), opts)


def usual_minutes(events: list[LoadEvent], now: datetime) -> int:
    """Your usual training time as minutes after midnight (median local start of recent sessions)."""
    minutes = sorted(e.start.astimezone().hour * 60 + e.start.astimezone().minute
                     for e in events if (now - e.start) <= timedelta(days=42))
    usual = minutes[len(minutes) // 2] if minutes else 18 * 60
    return round(usual / 15) * 15


def training_time(events: list[LoadEvent], now: datetime) -> datetime:
    """Today at your usual training time, or now if that has passed."""
    local = now.astimezone()
    usual = usual_minutes(events, now)
    at = datetime.combine(local.date(), time(usual // 60 % 24, usual % 60), local.tzinfo)
    return max(at, now)


def compute(conn: sqlite3.Connection, cfg: Any, now: datetime | None = None) -> dict[str, Any]:
    """Everything the CLI and the dashboard show for today, as plain data."""
    now = now or datetime.now(timezone.utc)
    ev = load_events(conn, cfg.athlete, cfg.readiness, cfg.lyfta, since=now - timedelta(days=42))
    wellness = recent_wellness(conn, 14, today=_local_day(now))
    all_t = load_templates(conn)
    active = active_templates(all_t, cfg.plan, _local_day(now))
    st = LoadSettings.from_dict(cfg.readiness.get("load"))
    from .plan import WeekSettings, plan_week
    first_at = training_time(ev, now)
    week = plan_week(ev, wellness, active, now, first_at, WeekSettings.from_dict((cfg.plan or {}).get("week")), st)
    views = []
    for label, at in [("today", first_at)]:
        t = assess(ev, wellness, active, at, st)
        views.append({
            "label": label, "at": at.isoformat(),
            "body": {"state": t.body.state, "points": t.body.points, "day": t.body.day,
                     "signals": [s.__dict__ for s in t.body.signals]},
            "muscles": [m.__dict__ for m in t.muscles],
            "options": [{"key": o.key, "title": o.title, "kind": o.kind, "intensity": o.intensity, "status": o.status,
                         "score": o.score, "reasons": o.reasons, "notes": o.notes, "better_in": o.better_in,
                         "profile": o.profile, "rules_out_today": o.rules_out_today,
                         "rules_out_tomorrow": o.rules_out_tomorrow} for o in t.options]})
    return {"generated": now.isoformat(), "views": views, "week": week,
            "events": [e.as_dict() for e in ev if (now - e.end) <= timedelta(days=14)],
            "wellness": wellness,
            "program": [{"title": t.title, "sets": t.sets, "last_done": t.last_done.isoformat() if t.last_done else None,
                         "profile": t.profile, "unknown": t.unknown} for t in active],
            "model": {"recovery_hours": RECOVERY_HOURS, "session_cap": SESSION_CAP, "groups": GROUPS,
                      "region": REGION}}

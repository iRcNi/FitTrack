"""The week planner: the best 7 days from today, built on the Today model."""
from datetime import date, datetime, timedelta, timezone

from runlab.lifts.program import Template
from runlab.readiness.load import LoadEvent, LoadSettings
from runlab.readiness.plan import WeekSettings, plan_week
from runlab.readiness.today import sport_profile

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)          # a Monday
ST = LoadSettings()

A = Template("a", "Full Body A", [], date(2026, 12, 1), {"chest": 4, "quads": 3, "upper back": 3, "triceps": 3, "calves": 2},
             sets=22, last_done=date(2026, 11, 30))
B = Template("b", "Full Body B", [], date(2026, 12, 1), {"lats": 4, "hamstrings": 3, "lower back": 3, "biceps": 3},
             sets=21, last_done=date(2026, 11, 26))
C = Template("c", "Full Body C", [], date(2026, 12, 1), {"chest": 3, "lats": 3, "hamstrings": 3, "quads": 2},
             sets=20, last_done=date(2026, 12, 2))


def wellness(sleep_h=7.5, hrv=50, bb=75):
    day = NOW.astimezone().date().isoformat()
    return [{"day": day, "sleep_s": sleep_h * 3600, "sleep_need_s": 8 * 3600, "sleep_score": 75, "hrv_night": hrv,
             "hrv_low": 47, "hrv_high": 55, "rhr": 54, "rhr_7d": 54, "bb_high": bb}]


def plan(events=(), well=None, now=NOW, ws=None):
    return plan_week(list(events), wellness() if well is None else well, [A, B, C], now, now, ws or WeekSettings(), ST)


def titles(day):
    return [s["title"] for s in day["sessions"]]


def test_a_fresh_week_meets_every_target_within_the_limits():
    w = plan()
    days = w["days"]
    assert len(days) == 7 and days[0]["date"] == NOW.astimezone().date().isoformat()
    assert w["missing"] == []
    assert w["counts"] == {"lift": 3, "long": 1, "quality": 1, "easy": 1}
    assert sum(1 for d in days if d["sessions"]) == 6                         # one rest day
    assert all(len(d["sessions"]) <= 1 for d in days)
    long_day = next(d for d in days if "Long run" in titles(d))
    assert long_day["weekday"] in ("sat", "sun")                             # only there is there time for it
    assert all(s["status"] in ("go", "caution") for d in days for s in d["sessions"])
    lifts = [t for d in days for t in titles(d) if t.startswith("Full Body")]
    assert sorted(lifts) == ["Full Body A", "Full Body B", "Full Body C"]   # each once
    assert lifts[0] == "Full Body B"                                         # done longest ago goes first
    assert w["rotation"] == ["Full Body B", "Full Body A", "Full Body C"]


def test_hard_sessions_are_not_stacked():
    days = plan()["days"]
    hard = [i for i, d in enumerate(days) if {"Long run", "Quality run (tempo / intervals)"} & set(titles(d))]
    assert all(b - a >= 2 for a, b in zip(hard, hard[1:]))


def test_a_session_done_today_counts_and_closes_the_day():
    start = NOW - timedelta(hours=3)
    done = LoadEvent(start, start + timedelta(minutes=60), "strength", "Full Body B", 60, 50,
                     dict(B.profile), kind="Full Body B")
    w = plan([done])
    assert w["days"][0]["done"][0]["title"] == "Full Body B" and w["days"][0]["sessions"] == []
    later = [t for d in w["days"][1:] for t in titles(d)]
    assert "Full Body B" not in later and {"Full Body A", "Full Body C"} <= set(later)


def test_a_bad_night_keeps_today_easy():
    days = plan(well=wellness(sleep_h=4.2, hrv=40, bb=20))["days"]
    today = days[0]
    assert today["rest"] or all(s["intensity"] == "easy" for s in today["sessions"])


def test_yesterdays_long_run_moves_hard_work_off_today():
    end = NOW - timedelta(hours=20)
    long_run = LoadEvent(end - timedelta(minutes=120), end, "running", "long run", 120, 120 * 1.5,
                         sport_profile("running", 120, 1.1, ST), kind="long", recovery_scale=0.8)
    today = plan([long_run])["days"][0]
    assert not {"Long run", "Quality run (tempo / intervals)"} & set(titles(today))


def test_late_evening_leaves_today_to_rest():
    late = datetime.combine(NOW.astimezone().date(), datetime.min.time().replace(hour=22),
                            NOW.astimezone().tzinfo)
    d0 = plan(now=late)["days"][0]
    assert d0["rest"] and d0["why"] == "too late today: rest"


def test_settings_from_config():
    ws = WeekSettings.from_dict({"days": 5, "minutes": 60, "long_days": ["Sunday"], "targets": {"swim": 1}})
    assert ws.days == 5 and ws.minutes == 60 and ws.long_days == (6,)
    assert ws.targets == {"lift": 3, "long": 1, "quality": 1, "easy": 1, "swim": 1}
    w = plan(ws=ws)
    assert sum(1 for d in w["days"] if d["sessions"]) <= 5
    assert all("Long run" not in titles(d) or d["weekday"] == "sun" for d in w["days"])
    assert WeekSettings.from_dict({"days": 12}).days == 7

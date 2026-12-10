"""Whole-body readiness: load model, recovery, body state and the ranked options."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from runlab.config import load_config
from runlab.lifts.program import Template
from runlab.readiness.load import LoadEvent, LoadSettings, events, trimp
from runlab.readiness.today import (BAD, GOOD, OK, assess, body_state, fatigue, recovered_pct, sport_profile)
from runlab.store import db

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
ST = LoadSettings()


def run(hours_ago, minutes=40, effort=1.0, kind="easy", hard=False):
    end = NOW - timedelta(hours=hours_ago)
    return LoadEvent(end - timedelta(minutes=minutes), end, "running", f"{kind} run", minutes,
                     minutes * 1.4 * effort, sport_profile("running", minutes, effort, ST), kind=kind, hard=hard)


def lift(hours_ago, muscles, title="Upper"):
    end = NOW - timedelta(hours=hours_ago)
    return LoadEvent(end - timedelta(hours=1), end, "strength", title, 60, 40, muscles, kind=title)


UPPER = Template("1", "Upper", [], date(2026, 9, 1), {"chest": 6, "lats": 6, "triceps": 4, "biceps": 4},
                 sets=20, last_done=date(2026, 12, 6))
LEGS = Template("2", "Legs", [], date(2026, 9, 1), {"quads": 6, "glutes": 5, "hamstrings": 4, "calves": 3},
                sets=18, last_done=date(2026, 12, 1))


def wellness(sleep_h=8.0, hrv=50, rhr=54, bb=80, day="2026-12-10"):
    return [{"day": day, "sleep_s": sleep_h * 3600, "sleep_need_s": 8 * 3600, "sleep_score": 80, "hrv_night": hrv,
             "hrv_low": 47, "hrv_high": 55, "rhr": rhr, "rhr_7d": 54, "bb_high": bb}]


def test_calibration_points():
    calves = lambda m, e: sport_profile("running", m, e, ST)["calves"]
    assert calves(40, 1.0) == pytest.approx(2.5, abs=0.2)          # easy run
    assert calves(35, 1.35) == pytest.approx(4.0, abs=0.4)         # tempo
    assert 5.5 <= calves(110, 1.05) <= 7.5                         # long run ~ a leg day
    assert sport_profile("swimming", 45, 1.0, ST)["lats"] < calves(45, 1.0)   # swims are gentler on muscle
    assert trimp(60, 140, 60, 190) == pytest.approx(60 * (80 / 130) * 0.64 * 2.718281828 ** (1.92 * 80 / 130), rel=1e-6)
    assert trimp(60, None, 60, 190) is None


def test_fatigue_fades_to_10_percent_after_recovery_hours():
    e = LoadEvent(NOW - timedelta(hours=49), NOW - timedelta(hours=48), "strength", "x", 60, 40, {"calves": 6.0})
    assert fatigue([e], NOW)["calves"] == pytest.approx(0.6, rel=1e-3)        # calves: 48 h
    assert recovered_pct(fatigue([e], NOW)["calves"]) == pytest.approx(90, abs=0.1)
    assert fatigue([e], NOW - timedelta(hours=50)) == {}                       # not happened yet


def test_after_a_hard_long_run_legs_wait_and_upper_body_goes():
    ev = [run(10, minutes=130, effort=1.6, kind="long", hard=False)]
    t = assess(ev, wellness(), [UPPER, LEGS], NOW)
    by = {o.title: o for o in t.options}
    assert by["Legs"].status == BAD and by["Legs"].better_in > 12
    assert by["Long run"].status != GOOD and by["Quality run (tempo / intervals)"].status != GOOD
    assert by["Upper"].status == GOOD and by["Swim"].status == GOOD
    assert t.options[0].status == GOOD
    calves = next(m for m in t.muscles if m.group == "calves")
    assert calves.state == "fatigued" and calves.main_source == "long run"


def test_poor_sleep_and_low_hrv_rule_out_hard_sessions():
    body = body_state(wellness(sleep_h=4.5, hrv=40, rhr=62, bb=20), [], NOW)
    assert body.state == "run down"
    t = assess([], wellness(sleep_h=4.5, hrv=40, rhr=62, bb=20), [UPPER, LEGS], NOW)
    by = {o.title: o for o in t.options}
    assert by["Quality run (tempo / intervals)"].status == BAD and by["Long run"].status == BAD
    assert by["Upper"].status == OK and by["Easy run"].status == GOOD
    assert t.options[0].title == "Rest or mobility"
    tired = body_state(wellness(sleep_h=6.5, bb=40), [], NOW)
    assert tired.state == "tired" and any(s.name == "Sleep" and s.points == -1 for s in tired.signals)
    assert body_state(wellness(), [], NOW).state == "fresh"
    assert body_state([], [], NOW).state == "normal"                  # no data: nothing to hold you back


def test_back_to_back_hard_runs_and_due_ordering():
    ev = [run(20, minutes=40, effort=1.35, kind="tempo", hard=True)]
    by = {o.title: o for o in assess(ev, wellness(), [UPPER], NOW).options}
    assert by["Quality run (tempo / intervals)"].status == OK
    assert any("last hard run" in r for r in by["Quality run (tempo / intervals)"].reasons)
    fresh = assess([], wellness(), [UPPER], NOW).options
    swim = next(o for o in fresh if o.title == "Swim")
    assert swim.notes == ["not done in the last 6 weeks"] and swim.score == 3.0


def test_events_use_lyfta_and_skip_the_matched_garmin_session(workspace):
    cfg = load_config(workspace[2])
    conn = db.connect(cfg.db_path)
    base = {"status": "ok", "fit_sha256": "x", "fit_file": "f", "parser_version": 1, "ingested_at": "x", "updated_at": "x"}
    start = (NOW - timedelta(hours=30)).isoformat()
    db.upsert_activity(conn, {**base, "activity_id": "g1", "sport": "training", "sub_sport": "strength_training",
                              "start_time_utc": start, "timer_s": 3600, "avg_hr": 120})
    db.upsert_activity(conn, {**base, "activity_id": "r1", "sport": "running", "sub_sport": "generic",
                              "start_time_utc": (NOW - timedelta(hours=5)).isoformat(), "timer_s": 2400,
                              "avg_hr": 150, "descent_m": 200, "has_gps": 1})
    db.upsert_activity(conn, {**base, "activity_id": "s1", "sport": "swimming", "sub_sport": "lap_swimming",
                              "start_time_utc": (NOW - timedelta(hours=50)).isoformat(), "timer_s": 1800})
    conn.execute("INSERT INTO lift_exercises VALUES ('2','Bench','weight_reps','[]','[\"24\"]','[\"44\"]','{}','x')")
    raw = {"workout_duration": "01:00:00"}
    conn.execute("INSERT INTO lift_workouts (workout_id, title, performed_at_utc, garmin_activity_id, raw_json, synced_at) "
                 "VALUES ('w1', 'Upper', ?, 'g1', ?, 'x')", (start, json.dumps(raw)))
    for i in range(3):
        conn.execute("INSERT INTO lift_sets (workout_id, exercise_index, set_index, exercise_id, exercise_name, "
                     "exercise_type, weight, reps, is_completed) VALUES ('w1', 0, ?, '2', 'Bench', 'weight_reps', 60, 8, 1)", (i,))
    conn.commit()
    ev = events(conn, {"resting_hr": 55, "max_hr": 195}, since=NOW - timedelta(days=7))
    assert [e.sport for e in ev] == ["swimming", "strength", "running"]              # g1 not counted twice
    lift_ev = ev[1]
    # first time on this lift: as heavy as ever, intensity 1.0
    assert lift_ev.muscles["chest"] == pytest.approx(3.0) and lift_ev.muscles["triceps"] == pytest.approx(1.5)
    assert lift_ev.trimp == pytest.approx(trimp(60, 120, 55, 195))                   # Garmin HR used for the lift
    swim, running = ev[0], ev[2]
    assert swim.trimp == pytest.approx(30 * ST.trimp_per_min["swimming"])          # no HR: per-minute fallback
    assert running.muscles["quads"] > running.muscles["hamstrings"] / 0.6 * 0.9    # descent adds to quads
    conn.close()


def test_each_option_says_what_it_rules_out_today_and_tomorrow():
    t = assess([], wellness(), [UPPER, LEGS], NOW)
    by = {o.title: o for o in t.options}
    tomorrow = lambda o: {x["title"] for x in o.rules_out_tomorrow}
    assert "Quality run (tempo / intervals)" in tomorrow(by["Long run"])          # hard runs need spacing
    assert tomorrow(by["Easy run"]) == set()                                      # an easy run costs nothing
    assert "Legs" not in {x["title"] for x in by["Upper"].rules_out_today}        # never a second lift the same day
    assert {"Long run", "Quality run (tempo / intervals)"} & tomorrow(by["Legs"])  # leg day blocks hard runs
    assert by["Rest or mobility"].rules_out_today == [] and by["Rest or mobility"].rules_out_tomorrow == []


def test_endurance_fatigue_clears_faster_than_lifting():
    easy = run(24, minutes=45)
    lifted = LoadEvent(easy.start, easy.end, "strength", "calf raises", 45, 30, dict(easy.muscles))
    easy.recovery_scale = 0.5
    assert fatigue([easy], NOW)["calves"] < fatigue([lifted], NOW)["calves"] / 2

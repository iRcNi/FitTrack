"""Lyfta saved workouts -> program with per-muscle profiles."""
import json
from datetime import date

from runlab.config import load_config
from runlab.lifts.program import active_templates, load_templates
from runlab.lifts.sync import sync_templates
from runlab.store import db

TODAY = date(2026, 12, 10)


class FakeLyfta:
    def __init__(self):
        self.cards = [
            {"id": 1, "title": "Full Body A", "date_created": "2026-12-01 10:00:00", "date_updated": "2026-12-01 10:00:00"},
            {"id": 2, "title": "Upper A", "date_created": "2026-09-01 10:00:00", "date_updated": "2026-09-01 10:00:00"},
            {"id": 3, "title": "Old Legs", "date_created": "2026-03-01 10:00:00", "date_updated": "2026-03-01 10:00:00"},
        ]
        self.detail_calls = []
        self.lookups = []

    def templates(self):
        return self.cards

    def template(self, tid):
        self.detail_calls.append(tid)
        ex = {"1": [("2", "Bench Press", 3), ("900", "Squat", 3)], "2": [("2", "Bench Press", 4)],
              "3": [("900", "Squat", 4)]}[tid]
        return {"title": "x", "exercises": [{"exercise_id": int(i), "excercise_name": n, "sets": [{}] * s} for i, n, s in ex]}

    def find_exercise(self, ex_id, name):
        self.lookups.append(ex_id)
        return {"id": ex_id, "name": name, "Target_muscles_id": '["27"]', "Synergist_muscles_id": '["13"]',
                "body_part_id": "[]", "exercise_type": "weight_reps"}


def setup(workspace):
    cfg = load_config(workspace[2])
    conn = db.connect(cfg.db_path)
    conn.execute("INSERT INTO lift_exercises VALUES ('2','Bench Press','weight_reps','[]','[\"24\"]','[\"44\",\"8\"]','{}','x')")
    conn.execute("INSERT INTO lift_workouts (workout_id, title, performed_at_utc, raw_json, synced_at) "
                 "VALUES ('w1', 'Upper A', '2026-12-06T14:00:00+00:00', '{}', 'x')")
    conn.commit()
    return cfg, conn


def test_templates_sync_profiles_and_unseen_exercises(workspace):
    cfg, conn = setup(workspace)
    fake = FakeLyfta()
    assert sync_templates(conn, fake) == 3
    assert fake.lookups == ["900"]                                # squat never performed: looked up once
    ts = {t.title: t for t in load_templates(conn)}
    fb = ts["Full Body A"]
    assert fb.profile["chest"] == 3 and fb.profile["triceps"] == 1.5 and fb.profile["quads"] == 3
    assert fb.profile["glutes"] == 1.5 and fb.leg_sets == 4.5 and fb.sets == 6 and not fb.unknown
    assert ts["Upper A"].last_done == date(2026, 12, 6)

    sync_templates(conn, fake)                                    # unchanged: no detail calls
    assert sorted(fake.detail_calls) == ["1", "2", "3"]
    fake.cards = fake.cards[:2]                                   # deleted in Lyfta
    sync_templates(conn, fake)
    assert {t.title for t in load_templates(conn)} == {"Full Body A", "Upper A"}
    conn.close()


def test_active_program_default_and_config(workspace):
    cfg, conn = setup(workspace)
    sync_templates(conn, FakeLyfta())
    ts = load_templates(conn)
    assert {t.title for t in active_templates(ts, {}, TODAY)} == {"Full Body A", "Upper A"}   # new + recently done
    assert [t.title for t in active_templates(ts, {"templates": ["old*"]}, TODAY)] == ["Old Legs"]
    conn.close()

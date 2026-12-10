"""Lyfta client, lift sync and Garmin matching, against a fake Lyfta server."""
from __future__ import annotations

import json
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from runlab import cli
from runlab.config import load_config
from runlab.lifts.lyfta import LyftaApiError, LyftaClient
from runlab.lifts.sync import match_garmin, parse_workout, reparse_lifts, sync_lifts
from runlab.store import db

KEY = "lyfta-test-key"


def workout(wid: int, when: str, title: str = "Push", weight: str = "60", reps: str = "8") -> dict:
    """Shaped like the Lyfta sandbox: numbers as strings, the 'excercise_name' typo."""
    return {
        "id": wid, "title": title, "workout_perform_date": when, "body_weight": "80",
        "total_volume": "1440",
        "exercises": [
            {"exercise_id": "11", "excercise_name": "Bench Press (Barbell)", "exercise_type": "weight_reps",
             "sets": [{"weight": weight, "reps": reps, "rir": "", "set_type_id": "1", "is_completed": True},
                      {"weight": weight, "reps": reps, "rir": "2", "set_type_id": "1", "is_completed": True,
                       "record_type": "1RM", "record_level": "gold", "record_value": "75"}]},
            {"exercise_id": "22", "excercise_name": "Plank", "exercise_type": "duration",
             "sets": [{"weight": "", "reps": "", "duration": "60", "is_completed": False}]},
        ],
    }


class FakeLyfta:
    def __init__(self):
        self.workouts: list[dict] = []
        self.requests: list[str] = []
        self.fail_next: list[int] = []

    def handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, body=b"", headers=None):
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                fake.requests.append(self.path)
                if fake.fail_next:
                    return self._reply(fake.fail_next.pop(0), b"slow down", {"Retry-After": "1"})
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._reply(401, b'{"message":"Unauthenticated."}')
                if url.path == "/api/v1/exercises":
                    body = {"status": True, "exercises": [
                        {"id": "11", "name": "Bench Press", "exercise_type": "weight_reps", "body_part_id": '["2"]',
                         "Target_muscles_id": '["25"]', "Synergist_muscles_id": '["8","24","44"]'},
                        {"id": "22", "name": "Plank", "exercise_type": "duration", "body_part_id": '["12"]',
                         "Target_muscles_id": '["28"]', "Synergist_muscles_id": "[]"}]}
                    return self._reply(200, json.dumps(body).encode())
                if url.path != "/api/v1/workouts":
                    return self._reply(404)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                items = sorted(fake.workouts, key=lambda w: w["workout_perform_date"], reverse=True)
                if "from" in q:
                    items = [w for w in items if q["from"] <= w["workout_perform_date"][:10] <= q["to"]]
                limit, page = int(q["limit"]), int(q["page"])
                body = {"status": True, "count": len(items), "total_pages": max(1, -(-len(items) // limit)),
                        "current_page": page, "workouts": items[(page - 1) * limit: page * limit]}
                self._reply(200, json.dumps(body).encode())

        return H


@pytest.fixture
def lyfta(monkeypatch):
    fake = FakeLyfta()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TEST_LYFTA_KEY", KEY)
    settings = {"api_key_env": "TEST_LYFTA_KEY", "request_delay_s": 0, "page_size": 2,
                "base_url": f"http://127.0.0.1:{server.server_address[1]}"}
    yield fake, settings
    server.shutdown()


def no_sleep(_):
    pass


def add_strength_session(cfg, aid: str, start_utc: str, avg_hr: float = 110):
    conn = db.connect(cfg.db_path)
    with conn:
        conn.execute("INSERT INTO activities (activity_id, status, sport, start_time_utc, avg_hr, fit_sha256, "
                     "fit_file, parser_version, ingested_at, updated_at) VALUES (?, 'ok', 'training', ?, ?, "
                     "'x', 'x', 1, 'now', 'now')", (aid, start_utc, avg_hr))
    conn.close()


def test_missing_key_is_a_setup_error(monkeypatch):
    monkeypatch.delenv("NOPE_LYFTA", raising=False)
    with pytest.raises(RuntimeError, match="NOPE_LYFTA"):
        LyftaClient({"api_key_env": "NOPE_LYFTA"})


def test_parse_workout_converts_strings_and_typo():
    w, sets = parse_workout(workout(1, "2026-12-01T17:05:00.000Z"))
    assert w["performed_at_utc"] == "2026-12-01T17:05:00+00:00"
    assert (w["n_exercises"], w["n_sets"], w["body_weight"], w["total_volume"]) == (2, 3, 80.0, 1440.0)
    bench = sets[1]
    assert bench["exercise_name"] == "Bench Press (Barbell)"
    assert (bench["weight"], bench["reps"], bench["rir"], bench["record_level"]) == (60.0, 8.0, 2.0, "gold")
    assert sets[0]["rir"] is None                       # "" -> None, not 0
    plank = sets[2]
    assert (plank["weight"], plank["duration_s"], plank["is_completed"]) == (None, 60.0, 0)


def test_client_pages_and_retries(lyfta):
    fake, settings = lyfta
    fake.workouts = [workout(i, f"2026-11-{i:02d}T18:00:00.000Z") for i in range(1, 6)]
    fake.fail_next = [429]
    sleeps = []
    got = list(LyftaClient(settings, sleep=sleeps.append).workouts())
    assert sorted(w["id"] for w in got) == [1, 2, 3, 4, 5]
    assert sum(1 for r in fake.requests if "page=" in r) == 4    # 1 throttled + 3 pages of 2
    assert max(sleeps) >= 1


def test_bad_key_fails_clearly(lyfta, monkeypatch):
    _, settings = lyfta
    monkeypatch.setenv("TEST_LYFTA_KEY", "wrong")
    with pytest.raises(LyftaApiError) as err:
        list(LyftaClient(settings, sleep=no_sleep).workouts())
    assert err.value.status == 401


def test_sync_is_idempotent_and_picks_up_edits(lyfta, workspace):
    fake, settings = lyfta
    _, _, cfg_path = workspace
    cfg = load_config(cfg_path)
    cfg.lyfta.update(settings)
    fake.workouts = [workout(1, "2026-11-20T18:00:00.000Z"), workout(2, "2026-12-01T18:00:00.000Z")]
    client = LyftaClient(settings, sleep=no_sleep)

    r = sync_lifts(cfg, client)
    assert (r.new, r.updated, r.unchanged, r.failed) == (2, 0, 0, 0)
    assert "from=" not in fake.requests[0]                       # first sync reads everything

    fake.requests.clear()
    fake.workouts[1] = workout(2, "2026-12-01T18:00:00.000Z", weight="62.5")   # edited in the app
    fake.workouts.append(workout(3, "2026-12-05T18:00:00.000Z", title="Legs"))
    r = sync_lifts(cfg, client)
    assert (r.new, r.updated) == (1, 1)
    assert "from=2026-11-24" in fake.requests[0]                 # newest stored (12-01) minus 7 days
    r = sync_lifts(cfg, client)
    assert (r.new, r.updated, r.unchanged) == (0, 0, 2)

    conn = db.connect(cfg.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM lift_workouts").fetchone()[0] == 3
        assert conn.execute("SELECT weight FROM lift_sets WHERE workout_id = '2' AND set_index = 0 "
                            "AND exercise_index = 0").fetchone()[0] == 62.5
        assert conn.execute("SELECT COUNT(*) FROM lift_sets").fetchone()[0] == 9
        conn.execute("DELETE FROM lift_sets")
        conn.commit()
        assert reparse_lifts(conn) == 3
        assert conn.execute("SELECT COUNT(*) FROM lift_sets").fetchone()[0] == 9
        runs = conn.execute("SELECT new, updated, unchanged, finished_at FROM lift_sync_runs ORDER BY id").fetchall()
        assert [tuple(x)[:3] for x in runs] == [(2, 0, 0), (1, 1, 0), (0, 0, 2)]
        assert all(x["finished_at"] for x in runs)
    finally:
        conn.close()


def test_one_bad_workout_does_not_stop_the_rest(lyfta, workspace):
    fake, settings = lyfta
    cfg = load_config(workspace[2])
    fake.workouts = [workout(1, "2026-11-20T18:00:00.000Z"), {"id": 2, "workout_perform_date": "2026-11-21",
                                                              "exercises": [{"sets": "garbage"}]}]
    bad = {"title": "no id", "workout_perform_date": "2026-11-22"}
    client = type("C", (), {"workouts": lambda self, since: iter(fake.workouts + [bad])})()
    r = sync_lifts(cfg, client)
    assert r.new == 2                            # tolerant parser: odd sets are skipped, not fatal
    assert r.failed == 1 and "KeyError" in r.errors[0][1]    # a workout without an id is reported


def test_matches_nearest_garmin_strength_session(workspace):
    cfg = load_config(workspace[2])
    conn = db.connect(cfg.db_path)
    for wid, when in (("a", "2026-12-01T18:00:00.000Z"), ("b", "2026-12-03T18:00:00.000Z")):
        w, sets = parse_workout(workout(wid, when))
        from runlab.lifts.sync import store_workout
        store_workout(conn, w, sets)
    conn.close()
    add_strength_session(cfg, "900", "2026-12-01T17:50:00+00:00")       # 10 min before "a"
    add_strength_session(cfg, "901", "2026-12-01T19:30:00+00:00")       # further away
    add_strength_session(cfg, "902", "2026-12-03T23:00:00+00:00")       # 5 h after "b": too far

    conn = db.connect(cfg.db_path)
    try:
        assert match_garmin(conn, 120) == 1
        rows = {r["workout_id"]: (r["garmin_activity_id"], r["match_delta_s"])
                for r in conn.execute("SELECT * FROM lift_workouts")}
        assert rows == {"a": ("900", 600), "b": (None, None)}
    finally:
        conn.close()


def test_sync_command_lifts_only(lyfta, workspace, capsys):
    fake, settings = lyfta
    _, _, cfg_path = workspace
    with cfg_path.open("a", encoding="utf-8") as f:
        f.write("[lyfta]\nenabled = true\n" + "".join(
            f'{k} = {json.dumps(v)}\n' for k, v in settings.items()))
    fake.workouts = [workout(1, "2026-12-01T18:00:00.000Z")]
    assert cli.main(["--config", str(cfg_path), "sync", "--lifts-only", "--no-analyze"]) == 0
    assert "lifts: new 1" in capsys.readouterr().out
    assert sum("/api/v1/exercises" in r for r in fake.requests) == 2   # page 2 repeats page 1: stop
    assert cli.main(["--config", str(cfg_path), "lifts"]) == 0
    out = capsys.readouterr().out
    assert "2026-12-01 Push" in out


def test_since_override(lyfta, workspace):
    fake, settings = lyfta
    cfg = load_config(workspace[2])
    fake.workouts = [workout(1, "2026-10-01T18:00:00.000Z"), workout(2, "2026-12-01T18:00:00.000Z")]
    r = sync_lifts(cfg, LyftaClient(settings, sleep=no_sleep), since=date(2026, 11, 1))
    assert r.new == 1


# ---- strength analysis ------------------------------------------------------

from datetime import datetime, timezone

from runlab.lifts.analysis import (StrengthSettings, e1rm, exercise_status, leg_work_before_runs, load,
                                   weekly_sets)
from runlab.lifts.muscles import groups_for, id_list
from runlab.lifts.sync import store_exercises, store_workout


def lift(wid, when, exercises, duration="01:00:00"):
    return {"id": wid, "title": "W", "workout_perform_date": when, "workout_duration": duration,
            "exercises": [{"exercise_id": eid, "excercise_name": name, "exercise_type": kind,
                           "sets": [{"weight": str(wt), "reps": str(r)} for wt, r in sets]}
                          for eid, name, kind, sets in exercises]}


BENCH = ("2", "Bench Press", "weight_reps")
SQUAT = ("18", "Full Squat", "weight_reps")
PULLUP = ("1468", "Assisted Pull-up", "bodyweight_assisted")


def seed(cfg, workouts):
    conn = db.connect(cfg.db_path)
    store_exercises(conn, [{"id": "2", "name": "Bench Press", "Target_muscles_id": '["25"]'},
                           {"id": "18", "name": "Full Squat", "Target_muscles_id": '["13","27"]'},
                           {"id": "1468", "name": "Assisted Pull-up", "Target_muscles_id": '["20"]'}])
    for w in workouts:
        store_workout(conn, *parse_workout(w))
    return conn


def test_e1rm_and_muscles():
    assert e1rm(100, 1) == 100
    assert e1rm(60, 10) == pytest.approx(80)
    assert e1rm(60, 15) is None and e1rm(0, 5) is None and e1rm(None, 5) is None
    assert id_list('["2","x", "5"]') == [2, 5] and id_list([3]) == [3] and id_list("bad") == []
    assert groups_for('["27","13","999"]') == ["glutes", "quads", "other"]


def test_verdicts_prs_and_assisted(workspace):
    cfg = load_config(workspace[2])
    conn = seed(cfg, [
        lift(1, "2026-11-01 15:00:00", [(*BENCH, [(60, 8), (60, 7)]), (*PULLUP, [(14, 8)])]),
        lift(2, "2026-11-04 15:00:00", [(*BENCH, [(62.5, 8)]), (*PULLUP, [(7, 6)])]),       # +4.2%, less assist
        lift(3, "2026-11-08 15:00:00", [(*BENCH, [(60, 8), (0, 0)]), (*PULLUP, [(14, 8)])]),  # -4.0%, more assist
        lift(4, "2026-11-11 15:00:00", [(*BENCH, [(60, 8)])]),                                  # held
    ])
    try:
        ws = load(conn)
    finally:
        conn.close()
    assert [w.verdict for w in ws] == ["baseline", "progressed", "regressed", "held"]
    b = [w.exercises[0] for w in ws]
    assert b[0].sets == 2 and b[0].best_e1rm == pytest.approx(76) and b[0].volume == 60 * 8 + 60 * 7
    assert b[1].change_pct == pytest.approx(4.2) and b[1].pr and not b[0].pr
    assert b[2].sets == 1                        # the 0-rep set is ignored
    assert [w.prs for w in ws] == [0, 1, 0, 0]
    p = [w.exercises[1] for w in ws[:3]]
    assert [e.outcome for e in p] == ["first", "progressed", "regressed"] and p[0].best_e1rm is None


def test_status_weekly_sets_and_leg_work(workspace):
    cfg = load_config(workspace[2])
    sessions = [lift(i, f"2026-10-{1 + 3 * i:02d} 15:00:00", [(*BENCH, [(60 + (2.5 if i == 0 else 0), 8)])])
                for i in range(5)]                                   # PR never beaten again -> stalled
    sessions.append(lift(9, "2026-11-30 15:00:00", [(*SQUAT, [(80, 5)] * 3)], duration="00:50:00"))
    conn = seed(cfg, sessions)
    with conn:
        conn.execute("INSERT INTO activities (activity_id, status, sport, start_time_utc, fit_sha256, fit_file, "
                     "parser_version, ingested_at, updated_at) VALUES ('r1', 'ok', 'running', "
                     "'2026-12-01T16:50:00+00:00', 'x', 'x', 1, 'now', 'now')")
    try:
        ws = load(conn)
        status = {s.name: s for s in exercise_status(ws, today=date(2026, 12, 2))}
        assert status["Bench Press"].status == "inactive"
        status = {s.name: s for s in exercise_status(ws, today=date(2026, 11, 10))}
        assert status["Bench Press"].status == "stalled" and status["Bench Press"].sessions_since_pr == 4
        assert status["Full Squat"].status == "new"
        weeks = weekly_sets(ws)
        assert weeks[date(2026, 11, 30)] == {"glutes": 3, "quads": 3}
        assert weeks[date(2026, 9, 28)]["chest"] == 2      # Oct 1 and Oct 4
        assert leg_work_before_runs(conn, ws) == {"r1": 25.0}        # squat ended 15:50, run 16:50 next day
        assert leg_work_before_runs(conn, ws, StrengthSettings(leg_hours=24)) == {}
    finally:
        conn.close()


def test_strength_command(workspace, capsys):
    cfg = load_config(workspace[2])
    seed(cfg, [lift(1, "2026-11-01 15:00:00", [(*BENCH, [(60, 8)])]),
               lift(2, "2026-11-04 15:00:00", [(*BENCH, [(62.5, 8)])])]).close()
    assert cli.main(["--config", str(workspace[2]), "strength", "--all"]) == 0
    out = capsys.readouterr().out
    assert "Bench Press" in out and "sets per muscle group" in out
    assert cli.main(["--config", str(workspace[2]), "lifts", "--detail"]) == 0
    out = capsys.readouterr().out
    assert "progressed" in out and "PR" in out


def test_dashboard_includes_lifts(workspace):
    from runlab.dashboard import build_dashboard
    from runlab.dashboard.build import DATA_MARKER
    cfg = load_config(workspace[2])
    seed(cfg, [lift(1, "2026-11-01 15:00:00", [(*BENCH, [(60, 8)]), (*SQUAT, [(80, 5)] * 3)]),
               lift(2, "2026-11-04 15:00:00", [(*BENCH, [(62.5, 8)])])]).close()
    html = build_dashboard(cfg).read_text(encoding="utf-8")
    assert DATA_MARKER not in html and 'id="tab-strength"' in html
    payload = json.loads(html.split("const DATA = ", 1)[1].split(";\n", 1)[0])
    lifts = payload["lifts"]
    assert [w["verdict"] for w in lifts["workouts"]] == ["baseline", "progressed"]
    assert lifts["workouts"][0]["leg_sets"] == 3
    bench = next(e for e in lifts["exercises"] if e["name"] == "Bench Press")
    assert [h["pr"] for h in bench["history"]] == [False, True]


def test_dashboard_lift_model_data(workspace):
    from runlab.dashboard import build_dashboard
    cfg = load_config(workspace[2])
    seed(cfg, [lift(1, "2026-11-01 15:00:00", [(*BENCH, [(60, 8)])]),
               lift(2, "2026-11-04 15:00:00", [(*BENCH, [(55, 8)])])]).close()
    html = build_dashboard(cfg).read_text(encoding="utf-8")
    lifts = json.loads(html.split("const DATA = ", 1)[1].split(";\n", 1)[0])["lifts"]
    e1, e2 = (w["exercises"][0] for w in lifts["workouts"])
    assert e1["intensity"] == 1.0 and e2["intensity"] == pytest.approx(55 / 60, abs=0.001)
    assert lifts["model"]["region"]["chest"] == "push" and "quads" in lifts["model"]["recovery_hours"]
    assert "chest" in lifts["model"]["groups"] and "other" not in lifts["model"]["groups"]


def test_synergists_are_separate_from_targets(workspace):
    cfg = load_config(workspace[2])
    conn = seed(cfg, [lift(1, "2026-11-01 15:00:00", [(*BENCH, [(60, 8)])])])
    store_exercises(conn, [{"id": "2", "name": "Bench Press", "Target_muscles_id": '["25"]',
                            "Synergist_muscles_id": '["8","24","44"]'}])
    try:
        e = load(conn)[0].exercises[0]
    finally:
        conn.close()
    assert e.groups == ["chest"] and e.syn_groups == ["front delts", "triceps"]

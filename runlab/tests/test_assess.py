"""Phase 3: zones, run types and verdicts."""
import json
import sqlite3
from datetime import timedelta

import numpy as np
import pytest
from conftest import make_fit
from test_analysis import T0, stream

from runlab.analysis.assess import (AssessSettings, RunInput, assess, baseline, classify,
                                    purpose_checks, tag_type, time_in_zones)
from runlab.analysis.runner import analyze
from runlab.analysis.zones import (ZoneResolver, Zones, config_zones, parse_garmin_zones,
                                   save_garmin_zones)
from runlab.cli import main
from runlab.config import ConfigError, load_config
from runlab.store import db

Z = Zones((130, 145, 160, 172, 185), "config:floors")
S = AssessSettings()
GARMIN_ZONES = [
    {"sport": "DEFAULT", "trainingMethod": "HR_RESERVE", "restingHeartRateUsed": 67,
     "lactateThresholdHeartRateUsed": 188, "maxHeartRateUsed": 206,
     "zone1Floor": 137, "zone2Floor": 150, "zone3Floor": 164, "zone4Floor": 178, "zone5Floor": 192},
]


# -------------------------------------------------------------------- zones

def test_zone_of():
    assert [Z.zone_of(h) for h in (120, 130, 150, 171, 172, 200)] == [0, 1, 2, 3, 4, 5]


def test_config_zones_from_lthr_and_floors():
    z = config_zones({"lthr": 170})
    assert z.floors == (128, 144, 153, 162, 170) and z.source == "config:lthr"
    assert config_zones({"hr_zone_floors": [120, 140, 150, 160, 170]}).floors == (120, 140, 150, 160, 170)
    assert config_zones({}) is None
    with pytest.raises(ConfigError):
        config_zones({"hr_zone_floors": [150, 140, 160, 170, 180]})
    with pytest.raises(ConfigError):
        config_zones({"lthr": "fast"})


def test_parse_garmin_prefers_running_entry():
    running = {**GARMIN_ZONES[0], "sport": "RUNNING", "zone1Floor": 140}
    assert parse_garmin_zones([GARMIN_ZONES[0], running])["floors"][0] == 140
    parsed = parse_garmin_zones(GARMIN_ZONES)
    assert parsed["floors"] == [137, 150, 164, 178, 192] and parsed["lthr"] == 188
    with pytest.raises(ValueError):
        parse_garmin_zones([])


def test_zone_history_dedup_and_resolution(tmp_path):
    conn = db.connect(tmp_path / "t.sqlite")
    assert save_garmin_zones(conn, parse_garmin_zones(GARMIN_ZONES))
    assert not save_garmin_zones(conn, parse_garmin_zones(GARMIN_ZONES))     # unchanged: not stored
    conn.execute("UPDATE hr_zones SET fetched_at = '2026-11-15T00:00:00+00:00'")
    newer = {**GARMIN_ZONES[0], "zone3Floor": 160}
    assert save_garmin_zones(conn, parse_garmin_zones([newer]))
    conn.execute("UPDATE hr_zones SET fetched_at = '2026-12-01T00:00:00+00:00' WHERE id = 2")

    r = ZoneResolver(conn, {})
    assert r.for_run("2026-10-01T00:00:00+00:00").floors[2] == 164        # older than all: oldest set
    assert r.for_run("2026-11-20T00:00:00+00:00").floors[2] == 164
    assert r.for_run("2026-12-05T00:00:00+00:00").floors[2] == 160
    assert ZoneResolver(conn, {"lthr": 170}).for_run("2026-12-05T00:00:00+00:00").source == "config:lthr"


# --------------------------------------------------------------- run types

def test_tags():
    assert tag_type("Sunday #Long run") == "long"
    assert tag_type("Track #vo2 #easy") == "intervals"      # first known tag wins
    assert tag_type("#lt cruise") == "threshold"
    assert tag_type("Riyadh Running #fun") is None and tag_type(None) is None


def tiz_for(hr, **kw):
    return time_in_zones(stream(hr=hr, **kw), Z)


def metrics(moving_s=3000, flags=(), **kw):
    return {"moving_s": moving_s, "flags": list(flags), **kw}


def test_time_in_zones_uses_window_and_falls_back_for_short_runs():
    s = stream(hr=150)
    s.loc[:599, "heart_rate"] = 175                          # warm-up in zone 4 is ignored
    tiz = time_in_zones(s, Z)
    assert tiz["basis"] == "window" and tiz["shares"][2] == 1.0 and tiz["avg_hr"] == 150
    assert time_in_zones(stream(minutes=12, hr=150), Z)["basis"] == "moving"


@pytest.mark.parametrize("hr,moving,expected", [
    (135, 1800, "recovery"), (135, 3600, "easy"), (150, 3000, "easy"),
    (165, 3000, "tempo"), (175, 3000, "threshold"), (150, 6000, "long"), (175, 6000, "threshold"),
])
def test_auto_classification(hr, moving, expected):
    assert classify("Run", metrics(moving), tiz_for(hr), Z, S)[0] == expected


def test_intervals_need_unsteady_pace_and_hard_efforts():
    hr = np.where((np.arange(50 * 60) // 120) % 2 == 0, 178.0, 140.0)
    s = stream()
    s["heart_rate"] = hr
    tiz = time_in_zones(s, Z)
    assert classify("Run", metrics(flags=["unsteady"]), tiz, Z, S)[0] == "intervals"
    assert classify("Run", metrics(), tiz, Z, S)[0] != "intervals"


def test_tag_overrides_auto_and_missing_zones_is_unknown():
    assert classify("Hard one #easy", metrics(), tiz_for(175), Z, S)[:2] == ("easy", "tag")
    assert classify("Run", metrics(), None, None, S)[0] == "unknown"


# ----------------------------------------------------------------- verdicts

def test_easy_run_too_hard_is_off():
    checks = purpose_checks("easy", metrics(), tiz_for(165), Z)
    assert checks[0]["status"] == "off" and "above zone 2" in checks[0]["message"]
    assert purpose_checks("easy", metrics(), tiz_for(150), Z)[0]["status"] == "good"


def test_long_run_checks_intensity_and_durability():
    checks = purpose_checks("long", metrics(decoupling_power_pct=6.5, decoupling_speed_pct=9), tiz_for(150), Z)
    assert [c["status"] for c in checks] == ["good", "ok"] and "power:HR" in checks[1]["message"]


def test_threshold_and_tempo():
    assert purpose_checks("threshold", metrics(), tiz_for(175), Z)[0]["status"] == "good"
    assert purpose_checks("tempo", metrics(), tiz_for(150), Z)[0]["status"] == "off"


def run(i, ef, run_type="easy", indoor=False, dew=10.0, days=0):
    start = (T0 + timedelta(days=days)).isoformat()
    return RunInput(str(i), start, "Run", indoor, {"ef_power": ef, "ef_speed": ef / 2, "flags": []},
                    dew, run_type)


def test_baseline_needs_enough_similar_runs():
    history = [run(1, 1.30, days=1), run(2, 1.32, days=2), run(3, 1.31, "tempo", days=3),
               run(4, 1.40, indoor=True, days=4)]
    current = run(9, 1.40, days=10)
    assert baseline(current, history, S) is None                        # only 2 aerobic outdoor peers
    history.append(run(5, 1.34, "long", days=5))
    b = baseline(current, history, S)
    assert b["baseline_n"] == 3 and b["baseline_ef"] == 1.32
    assert b["ef_delta_pct"] == pytest.approx(6.06, abs=0.01) and "better than" in b["check"]["message"]


def test_baseline_mentions_heat():
    history = [run(i, 1.35, dew=5, days=i) for i in range(1, 5)]
    b = baseline(run(9, 1.28, dew=17, days=10), history, S)
    assert "heat/humidity" in b["check"]["message"] and b["ef_delta_pct"] < 0


def test_race_gets_no_verdict():
    out = assess(RunInput("1", T0.isoformat(), "10k #race", False, metrics(), None), tiz_for(180), Z, [], S)
    assert out["run_type"] == "race" and out["verdict"] == "n/a"


# -------------------------------------------------------------- end to end

def test_analyze_assesses_runs_with_config_zones(workspace, capsys):
    _, inbox, cfg_path = workspace
    cfg_path.write_text(cfg_path.read_text().replace("[sync]", "[athlete]\nlthr = 170\n[sync]"))
    (inbox / "100.fit").write_bytes(make_fit(start=T0, minutes=40, hr_base=125))
    (inbox / "101.fit").write_bytes(make_fit(start=T0 + timedelta(days=1), minutes=40, hr_base=150))
    (inbox / "101.json").write_text(json.dumps({"activityName": "Steady #tempo"}))
    assert main(["--config", str(cfg_path), "sync"]) == 0

    conn = sqlite3.connect(load_config(cfg_path).db_path)
    conn.row_factory = sqlite3.Row
    rows = {r["activity_id"]: r for r in conn.execute("SELECT * FROM run_assessments")}
    assert rows["100"]["type_source"] == "auto" and rows["100"]["verdict"] in ("good", "ok", "off")
    assert rows["101"]["run_type"] == "tempo" and rows["101"]["type_source"] == "tag"

    analyze(load_config(cfg_path), weather=False)             # second pass reuses time-in-zone
    assert conn.execute("SELECT COUNT(*) FROM run_assessments").fetchone()[0] == 2

    capsys.readouterr()
    assert main(["--config", str(cfg_path), "runs"]) == 0
    assert main(["--config", str(cfg_path), "show", "101"]) == 0
    assert main(["--config", str(cfg_path), "zones"]) == 0
    out = capsys.readouterr().out
    assert "#tempo" in out and "verdict:" in out and "config:lthr" in out


def test_zones_command_without_zones(workspace, capsys):
    _, _, cfg_path = workspace
    assert main(["--config", str(cfg_path), "zones"]) == 1
    assert "no heart-rate zones" in capsys.readouterr().out

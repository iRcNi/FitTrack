"""Phase 2: run metrics, weather lookup and the analyze command."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from conftest import make_fit

from runlab.analysis import weather as wx
from runlab.analysis.metrics import AnalysisSettings, analyze_run, start_position
from runlab.analysis.runner import analyze
from runlab.cli import main
from runlab.config import ConfigError, load_config
from runlab.ingest.fetchers import FolderFetcher
from runlab.sync import sync

T0 = datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)


def stream(minutes=50, speed=2.5, hr=150.0, hr_end=None, power=250.0, gap_at_s=None, gap_s=120,
           lat=24.71, lon=46.67, alt=None):
    """Synthetic 1 Hz stream. HR ramps linearly from ``hr`` to ``hr_end`` if given."""
    n = minutes * 60
    t = np.arange(n, dtype=float)
    if gap_at_s is not None:
        t = np.where(t >= gap_at_s, t + gap_s, t)
    speed_arr = np.broadcast_to(speed, n).astype(float) if np.ndim(speed) == 0 else np.asarray(speed, float)
    hr_arr = np.full(n, hr) if hr_end is None else np.linspace(hr, hr_end, n)
    return pd.DataFrame({
        "timestamp": pd.to_datetime([T0 + timedelta(seconds=float(s)) for s in t], utc=True),
        "elapsed_s": t,
        "distance_m": np.cumsum(speed_arr),
        "speed_mps": speed_arr,
        "heart_rate": hr_arr,
        "cadence": np.full(n, 82.5),
        "altitude_m": np.full(n, 600.0) if alt is None else alt,
        "lat": np.full(n, lat), "lon": np.full(n, lon),
        "power_w": np.full(n, power) if power is not None else np.full(n, np.nan),
        "temperature_c": np.nan, "vertical_oscillation_mm": np.nan,
        "stance_time_ms": np.nan, "step_length_mm": np.nan,
    })


# ------------------------------------------------------------------ metrics

def test_steady_run_has_expected_ef_and_no_decoupling():
    m = analyze_run(stream())
    assert m["ef_speed"] == pytest.approx(2.5 * 60 / 150, abs=1e-3)
    assert m["ef_power"] == pytest.approx(250 / 150, abs=1e-3)
    assert m["decoupling_speed_pct"] == pytest.approx(0, abs=0.01)
    assert m["avg_cadence_spm"] == 165.0
    assert m["flags"] == []
    assert m["window_s"] == pytest.approx(50 * 60 - 1 - 600 - 60, abs=2)


def test_hr_drift_shows_as_positive_decoupling():
    m = analyze_run(stream(hr=140, hr_end=160))
    assert 4 < m["decoupling_speed_pct"] < 8
    assert m["decoupling_power_pct"] == pytest.approx(m["decoupling_speed_pct"], abs=0.01)
    assert m["hr_drift_bpm"] > 5


def test_warmup_is_excluded():
    s = stream()
    s.loc[:599, "heart_rate"] = 110.0                       # warm-up HR would raise EF
    assert analyze_run(s)["ef_speed"] == pytest.approx(1.0, abs=1e-3)


def test_pause_adds_no_moving_time():
    m = analyze_run(stream(minutes=40, gap_at_s=1500, gap_s=300))
    assert m["moving_s"] == pytest.approx(40 * 60 - 2, abs=2)


def test_standing_still_is_not_moving():
    speed = np.full(40 * 60, 2.5)
    speed[1500:1800] = 0.0
    m = analyze_run(stream(minutes=40, speed=speed))
    assert m["moving_s"] == pytest.approx(40 * 60 - 300, abs=3)
    assert m["avg_speed_mps"] == pytest.approx(2.5)


def test_intervals_are_flagged_unsteady():
    speed = np.where((np.arange(50 * 60) // 120) % 2 == 0, 4.0, 2.0)
    m = analyze_run(stream(speed=speed, power=None))
    assert "unsteady" in m["flags"] and "no_power" in m["flags"]


def test_short_run_has_ef_but_no_decoupling():
    m = analyze_run(stream(minutes=25))
    assert m["ef_speed"] is not None
    assert m["decoupling_speed_pct"] is None and "too_short" in m["flags"]
    m = analyze_run(stream(minutes=12))
    assert m["ef_speed"] is None


def test_hills_and_treadmill_flags():
    alt = 600 + 30 * np.sin(np.arange(50 * 60) / 120)       # ~ 30 m up per 6 min
    assert "hilly" in analyze_run(stream(alt=alt))["flags"]
    m = analyze_run(stream(alt=alt), treadmill=True)
    assert "treadmill" in m["flags"] and "hilly" not in m["flags"]


def test_settings_validation():
    assert AnalysisSettings.from_dict({"warmup_s": 300}).warmup_s == 300
    with pytest.raises(ConfigError):
        AnalysisSettings.from_dict({"warmup": 300})


def test_start_position_ignores_null_island():
    s = stream()
    s.loc[:5, ["lat", "lon"]] = 0.0
    assert start_position(s) == (24.71, 46.67)
    s["lat"] = np.nan
    assert start_position(s) is None


# ------------------------------------------------------------------ weather

def hourly_payload(start, hours=4, temp0=20.0):
    times = [(start.replace(minute=0, second=0) + timedelta(hours=h)) for h in range(hours)]
    return {"hourly": {
        "time": [t.strftime("%Y-%m-%dT%H:%M") for t in times],
        "temperature_2m": [temp0 + 2 * h for h in range(hours)],
        "dew_point_2m": [10.0] * hours,
        "relative_humidity_2m": [50.0] * hours,
        "apparent_temperature": [temp0 + 1 + 2 * h for h in range(hours)],
        "wind_speed_10m": [12.0] * hours,
    }}


def test_weather_interpolates_over_the_run():
    calls = []

    def fake(url):
        calls.append(url)
        return json.dumps(hourly_payload(T0)).encode()

    start, end = T0 + timedelta(minutes=30), T0 + timedelta(minutes=90)
    w = wx.lookup(24.7136, 46.6753, start, end, now=T0 + timedelta(days=30), http_get=fake)
    assert w["temp_c"] == pytest.approx(22.0, abs=0.05)      # 20 at 14:00, 22 at 15:00, 24 at 16:00
    assert w["source"] == "open-meteo-archive" and (w["lat"], w["lon"]) == (24.71, 46.68)
    assert "latitude=24.71" in calls[0] and "longitude=46.68" in calls[0]


def test_recent_runs_use_forecast_api_and_fall_back():
    calls = []

    def fake(url):
        calls.append(url)
        if "archive" in url:
            return json.dumps({"hourly": {"time": [], }}).encode()
        return json.dumps(hourly_payload(T0)).encode()

    w = wx.lookup(24.7, 46.7, T0, T0 + timedelta(hours=1), now=T0 + timedelta(days=2), http_get=fake)
    assert w["source"] == "open-meteo-forecast" and all("archive" not in c for c in calls)
    w = wx.lookup(24.7, 46.7, T0, T0 + timedelta(hours=1), now=T0 + timedelta(days=6), http_get=fake)
    assert w["source"] == "open-meteo-forecast" and any("archive" in c for c in calls)


def test_weather_error_is_raised_when_no_source_has_data():
    def fake(url):
        return json.dumps({"error": True, "reason": "out of range"}).encode()
    with pytest.raises(wx.WeatherError, match="out of range"):
        wx.lookup(24.7, 46.7, T0, T0 + timedelta(hours=1), now=T0 + timedelta(days=30), http_get=fake)


# ------------------------------------------------------------- analyze command

@pytest.fixture
def synced(workspace):
    tmp, inbox, cfg_path = workspace
    cfg_path.write_text(cfg_path.read_text().replace("enabled = false", "enabled = true"))
    for i in range(2):
        (inbox / f"{7000 + i}.fit").write_bytes(make_fit(start=T0 + timedelta(days=i), minutes=40))
    cfg = load_config(cfg_path)
    sync(cfg, FolderFetcher(inbox))
    return cfg


def test_analyze_stores_metrics_and_weather_once(synced):
    calls = []

    def fake(url):
        calls.append(url)
        return json.dumps(hourly_payload(T0 - timedelta(hours=1), hours=72)).encode()

    now = T0 + timedelta(days=30)
    first = analyze(synced, http_get=fake, now=now, sleep=lambda s: None)
    assert (first.analyzed, first.weather, first.failed) == (2, 2, 0)
    second = analyze(synced, http_get=fake, now=now, sleep=lambda s: None)
    assert (second.analyzed, second.weather, second.skipped) == (0, 0, 2) and len(calls) == 2

    conn = sqlite3.connect(synced.db_path)
    conn.row_factory = sqlite3.Row
    m = conn.execute("SELECT * FROM run_metrics WHERE activity_id = '7000'").fetchone()
    assert m["ef_speed"] > 0 and m["decoupling_speed_pct"] is not None
    w = conn.execute("SELECT * FROM weather WHERE activity_id = '7000'").fetchone()
    assert w["status"] == "ok" and w["temp_c"] is not None


def test_failed_weather_is_retried(synced):
    def broken(url):
        raise OSError("offline")

    now = T0 + timedelta(days=30)
    analyze(synced, http_get=broken, now=now, sleep=lambda s: None)
    conn = sqlite3.connect(synced.db_path)
    assert {r[0] for r in conn.execute("SELECT status FROM weather")} == {"error"}
    retry = analyze(synced, http_get=lambda u: json.dumps(hourly_payload(T0, 72)).encode(),
                    now=now, sleep=lambda s: None)
    assert retry.analyzed == 0 and retry.weather == 2
    assert {r[0] for r in conn.execute("SELECT status FROM weather")} == {"ok"}


def test_cli_analyze_and_runs(workspace, capsys):
    _, inbox, cfg_path = workspace
    (inbox / "8000.fit").write_bytes(make_fit(start=T0, minutes=40))
    assert main(["--config", str(cfg_path), "sync"]) == 0          # sync also analyzes
    assert main(["--config", str(cfg_path), "runs"]) == 0
    out = capsys.readouterr().out
    assert "analyzed 1" in out and "EFpw" in out
    assert main(["--config", str(cfg_path), "analyze", "--force", "--no-weather"]) == 0
    assert main(["--config", str(cfg_path), "show", "8000"]) == 0
    assert "ef_speed" in capsys.readouterr().out

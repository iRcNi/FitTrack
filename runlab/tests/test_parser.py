from datetime import datetime, timezone

import pytest
from conftest import make_fit, zip_bytes
from fit_tool.profile.profile_type import Sport

from runlab.ingest.fit_parser import RECORD_COLUMNS, FitParseFailure, parse_fit, unwrap_fit


def test_summary_and_stream():
    p = parse_fit(make_fit(minutes=40, pause_at_s=600))
    s = p.summary
    assert s["sport"] == "running"
    assert s["start_time"] == datetime(2026, 12, 8, 3, 10, tzinfo=timezone.utc)
    assert s["local_offset_s"] == 3 * 3600
    assert s["start_time_local"] == datetime(2026, 12, 8, 6, 10)
    assert s["elapsed_s"] == 2400 and s["timer_s"] < s["elapsed_s"]
    assert s["has_hr"] and s["has_gps"] and not s["has_power"]

    r = p.records
    assert list(r.columns) == RECORD_COLUMNS
    assert r["timestamp"].is_monotonic_increasing and r["timestamp"].is_unique
    assert r["speed_mps"].iloc[0] == pytest.approx(2.08)
    assert r["cadence"].iloc[0] == pytest.approx(82.5)             # fractional cadence added
    assert r["lat"].between(24, 25).all()                         # degrees, not semicircles
    assert r["elapsed_s"].iloc[0] == 0
    assert (r["elapsed_s"].diff().dropna() == 61).sum() == 1       # the 60 s pause gap


def test_laps_and_events():
    p = parse_fit(make_fit(minutes=40))
    assert len(p.laps) >= 4
    assert p.laps["trigger"].iloc[0] == "distance"
    pairs = list(zip(p.events["event"], p.events["event_type"]))
    assert ("timer", "stop_all") in pairs and pairs.count(("timer", "start")) == 2


def test_zip_wrapped_file_is_unwrapped():
    fit = make_fit(minutes=5)
    assert unwrap_fit(zip_bytes(fit)) == fit
    assert parse_fit(zip_bytes(fit)).summary["n_records"] == parse_fit(fit).summary["n_records"]


def test_missing_session_falls_back_to_records():
    p = parse_fit(make_fit(minutes=10, with_session=False, pause_at_s=None))
    assert p.summary["sport"] == "unknown"
    assert p.summary["distance_m"] > 1000
    assert p.summary["avg_hr"] is not None
    assert any("no session" in w for w in p.warnings)


def test_other_sport():
    assert parse_fit(make_fit(minutes=5, sport=Sport.CYCLING)).summary["sport"] == "cycling"


@pytest.mark.parametrize("data", [b"", b"hello world, not a fit file", b"PK\x03\x04broken"])
def test_garbage_is_rejected(data):
    with pytest.raises(FitParseFailure):
        parse_fit(data)


def test_truncated_file_keeps_partial_records():
    fit = make_fit(minutes=20)
    p = parse_fit(fit[: len(fit) // 2])
    assert 0 < p.summary["n_records"] < parse_fit(fit).summary["n_records"]
    assert p.warnings

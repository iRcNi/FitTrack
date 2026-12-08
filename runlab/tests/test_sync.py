import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pandas as pd
from conftest import make_fit, zip_bytes
from fit_tool.profile.profile_type import Sport

from runlab.cli import main
from runlab.config import load_config
from runlab.ingest.fetchers import ActivityRef, FolderFetcher
from runlab.sync import reparse, sync

DAY = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def _fill_inbox(inbox, n=3):
    for i in range(n):
        start = DAY + timedelta(days=i)
        (inbox / f"{1000 + i}_ACTIVITY.fit").write_bytes(make_fit(start=start, minutes=15))
        (inbox / f"{1000 + i}_ACTIVITY.json").write_text(
            json.dumps({"activityId": 1000 + i, "activityName": f"Run {i} #easy"}), encoding="utf-8")


def _db(cfg):
    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def test_first_sync_then_idempotent(workspace):
    _, inbox, cfg_path = workspace
    _fill_inbox(inbox)
    cfg = load_config(cfg_path)

    first = sync(cfg, FolderFetcher(inbox))
    assert first.counts() == {"new": 3, "updated": 0, "skipped": 0, "failed": 0}
    second = sync(cfg, FolderFetcher(inbox))
    assert second.counts() == {"new": 0, "updated": 0, "skipped": 3, "failed": 0}

    conn = _db(cfg)
    row = conn.execute("SELECT * FROM activities WHERE activity_id = '1001'").fetchone()
    assert row["name"] == "Run 1 #easy"
    assert row["start_time_local"].startswith("2026-12-02T06:00")
    assert (cfg.data_dir / row["fit_file"]).is_file()
    stream = pd.read_parquet(cfg.data_dir / row["stream_file"])
    assert len(stream) == row["n_records"] and str(stream["timestamp"].dt.tz) == "UTC"
    assert conn.execute("SELECT COUNT(*) FROM laps WHERE activity_id = '1001'").fetchone()[0] > 0
    assert conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 2


def test_renamed_activity_updates_metadata_only(workspace):
    _, inbox, cfg_path = workspace
    _fill_inbox(inbox, n=1)
    cfg = load_config(cfg_path)
    sync(cfg, FolderFetcher(inbox))

    (inbox / "1000_ACTIVITY.json").write_text(json.dumps({"activityName": "Long run #long"}))
    calls = []

    class Spy(FolderFetcher):
        def download_fit(self, activity_id):
            calls.append(activity_id)
            return super().download_fit(activity_id)

    result = sync(cfg, Spy(inbox))
    assert result.updated == 1 and calls == []          # no re-download
    assert _db(cfg).execute("SELECT name FROM activities").fetchone()[0] == "Long run #long"


def test_bad_file_does_not_stop_sync_and_is_retried(workspace):
    _, inbox, cfg_path = workspace
    _fill_inbox(inbox, n=2)
    (inbox / "9999_ACTIVITY.fit").write_bytes(b"corrupt")
    cfg = load_config(cfg_path)

    result = sync(cfg, FolderFetcher(inbox))
    assert result.new == 2 and result.failed == 1
    conn = _db(cfg)
    assert conn.execute("SELECT attempts FROM ingest_errors WHERE activity_id='9999'").fetchone()[0] == 1

    (inbox / "9999_ACTIVITY.fit").write_bytes(make_fit(start=DAY + timedelta(days=5), minutes=5))
    again = sync(cfg, FolderFetcher(inbox))
    assert again.new == 1 and again.failed == 0
    assert conn.execute("SELECT COUNT(*) FROM ingest_errors").fetchone()[0] == 0


def test_zip_input_and_sport_filter(workspace):
    tmp, inbox, cfg_path = workspace
    (inbox / "2000.zip").write_bytes(zip_bytes(make_fit(start=DAY, minutes=5)))
    (inbox / "2001.fit").write_bytes(make_fit(start=DAY, minutes=5, sport=Sport.CYCLING))
    cfg_path.write_text(cfg_path.read_text() + 'sports = ["running"]\n')
    cfg = load_config(cfg_path)

    assert sync(cfg, FolderFetcher(inbox)).new == 2
    rows = {r["activity_id"]: r for r in _db(cfg).execute("SELECT * FROM activities")}
    assert rows["2000"]["status"] == "ok" and rows["2000"]["stream_file"]
    assert rows["2001"]["status"] == "filtered" and rows["2001"]["stream_file"] is None
    assert sync(cfg, FolderFetcher(inbox)).skipped == 2  # filtered ones are not re-downloaded


def test_reparse_rebuilds_from_archive(workspace):
    _, inbox, cfg_path = workspace
    _fill_inbox(inbox, n=2)
    cfg = load_config(cfg_path)
    sync(cfg, FolderFetcher(inbox))
    for f in inbox.iterdir():
        f.unlink()                                       # originals gone: archive must suffice
    result = reparse(cfg)
    assert result.updated == 2 and result.failed == 0


def test_parser_upgrade_triggers_rebuild_without_download(workspace, monkeypatch):
    _, inbox, cfg_path = workspace
    _fill_inbox(inbox, n=1)
    cfg = load_config(cfg_path)
    sync(cfg, FolderFetcher(inbox))
    monkeypatch.setattr("runlab.sync.PARSER_VERSION", 99)

    class NoDownload(FolderFetcher):
        def download_fit(self, activity_id):
            raise AssertionError("should rebuild from archive")

    assert sync(cfg, NoDownload(inbox)).updated == 1
    assert _db(cfg).execute("SELECT parser_version FROM activities").fetchone()[0] == 99


def test_since_window_uses_latest_minus_overlap(workspace):
    _, inbox, cfg_path = workspace
    _fill_inbox(inbox, n=2)
    cfg = load_config(cfg_path)
    sync(cfg, FolderFetcher(inbox))
    seen = []

    class Recorder:
        name = "recorder"

        def list_activities(self, since):
            seen.append(since)
            return [ActivityRef("1001", {"activityName": "Run 1 #easy", "activityId": 1001})]

        def download_fit(self, activity_id):
            raise AssertionError

    sync(cfg, Recorder())
    assert seen[0] == DAY + timedelta(days=1) - timedelta(days=cfg.sync.overlap_days)


def test_cli_end_to_end(workspace, capsys, monkeypatch):
    tmp, inbox, cfg_path = workspace
    _fill_inbox(inbox, n=2)
    assert main(["--config", str(cfg_path), "sync"]) == 0
    assert main(["--config", str(cfg_path), "status"]) == 0
    assert main(["--config", str(cfg_path), "show", "1000"]) == 0
    out = capsys.readouterr().out
    assert "new 2" in out and "activities: 2" in out and "heart_rate" in out

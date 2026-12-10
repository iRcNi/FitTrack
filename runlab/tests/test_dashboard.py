"""Local HTML dashboard build."""
import json
import re
from datetime import timedelta

from conftest import make_fit
from test_analysis import T0, stream

from runlab.cli import main
from runlab.config import load_config
from runlab.dashboard.build import DATA_MARKER, _json_for_script, build_dashboard, downsample


def embedded(html: str) -> dict:
    m = re.search(r"const DATA = (.*?);\n", html)
    assert m, "data not embedded"
    return json.loads(m.group(1).replace("<\\/", "</"))


def synced_workspace(workspace, names=("Morning run", "Long one #long")):
    _, inbox, cfg_path = workspace
    cfg_path.write_text(cfg_path.read_text().replace("[sync]", "[athlete]\nlthr = 170\n[sync]"))
    for i, name in enumerate(names):
        (inbox / f"{300 + i}.fit").write_bytes(make_fit(start=T0 + timedelta(days=i), minutes=40))
        (inbox / f"{300 + i}.json").write_text(json.dumps({"activityName": name}))
    assert main(["--config", str(cfg_path), "sync"]) == 0      # sync analyzes and builds the dashboard
    return load_config(cfg_path)


def test_sync_builds_dashboard_with_runs_and_streams(workspace):
    cfg = synced_workspace(workspace)
    index = cfg.data_dir / "dashboard" / "index.html"
    html = index.read_text(encoding="utf-8")
    assert DATA_MARKER not in html and "<script src=\"http" not in html   # nothing loaded from the web
    data = embedded(html)
    runs = {r["id"]: r for r in data["runs"]}
    assert set(runs) == {"300", "301"}
    assert runs["301"]["type"] == "long" and runs["301"]["type_source"] == "tag"
    assert runs["300"]["ef"] and runs["300"]["tiz"]["shares"]          # synthetic FIT has no power
    assert data["zones"]["latest"].startswith("config:lthr")
    stream_file = cfg.data_dir / "dashboard" / runs["300"]["stream"]
    body = stream_file.read_text(encoding="utf-8")
    assert body.startswith("window.runlabStream(") and '"hr":[' in body


def test_rebuild_reuses_stream_files_and_removes_stale(workspace):
    cfg = synced_workspace(workspace)
    streams = cfg.data_dir / "dashboard" / "streams"
    stale = streams / "999-deadbeef.js"
    stale.write_text("old")
    before = {p.name: p.stat().st_mtime_ns for p in streams.glob("3*.js")}
    build_dashboard(cfg)
    after = {p.name: p.stat().st_mtime_ns for p in streams.glob("3*.js")}
    assert before == after and not stale.exists()


def test_run_names_cannot_break_out_of_the_script(workspace):
    cfg = synced_workspace(workspace, names=("</script><script>alert(1)</script>",))
    html = (cfg.data_dir / "dashboard" / "index.html").read_text(encoding="utf-8")
    assert "</script><script>alert(1)" not in html
    assert embedded(html)["runs"][0]["name"] == "</script><script>alert(1)</script>"
    assert "<\\/script>" in _json_for_script({"x": "</script>"})


def test_downsample_buckets_and_pace():
    d = downsample(stream(minutes=10, speed=2.5, hr=150.0))
    assert d["t"][:3] == [0, 5, 10] and len(d["t"]) == 120
    assert d["hr"][0] == 150 and d["pace"][0] == 400 and d["power"][0] == 250
    t = downsample(stream(minutes=10, gap_at_s=300, gap_s=120))["t"]
    assert 295 in t and 420 in t and not any(300 <= v < 420 for v in t)   # the pause stays a gap


def test_dashboard_command(workspace, capsys):
    synced_workspace(workspace)
    _, _, cfg_path = workspace
    assert main(["--config", str(cfg_path), "dashboard", "--no-open"]) == 0
    assert "index.html" in capsys.readouterr().out


def test_calendar_tab_and_activity_ids(workspace):
    cfg = synced_workspace(workspace)
    html = (cfg.data_dir / "dashboard" / "index.html").read_text(encoding="utf-8")
    assert 'id="tab-calendar"' in html and "function renderCalendar" in html
    today = embedded(html)["today"]
    assert [v["label"] for v in today["views"]] == ["today"]
    assert all("rules_out_tomorrow" in o for o in today["views"][0]["options"])
    assert {o["key"] for o in today["views"][0]["options"]} >= {"run:easy", "run:quality", "run:long", "swim", "rest"}
    assert isinstance(today["events"], list) and today["model"]["session_cap"] == 6.0
    assert all({"id", "name", "start", "sport"} <= set(o) for o in embedded(html)["other"])

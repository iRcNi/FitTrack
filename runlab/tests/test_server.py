"""`runlab serve`: static dashboard plus a guarded sync endpoint."""
import http.client
import json
import sys
import threading
import time

import pytest

from runlab.dashboard.server import make_server


@pytest.fixture
def served(tmp_path):
    (tmp_path / "index.html").write_text("<!doctype html><title>runlab</title>", encoding="utf-8")
    cfg = tmp_path / "config.toml"
    cfg.write_text("")
    server = make_server(tmp_path, cfg, port=0,
                         command=[sys.executable, "-c", "import time; time.sleep(0.3); print('new 2')"],
                         today=lambda: {"views": [{"label": "now"}]})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def call(port, method, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, headers=headers or {})
    r = conn.getresponse()
    body = r.read()
    conn.close()
    return r.status, body


def test_serves_dashboard_and_runs_one_sync_at_a_time(served):
    port = served
    origin = {"Origin": f"http://127.0.0.1:{port}"}
    status, body = call(port, "GET", "/")
    assert status == 200 and b"runlab" in body
    assert call(port, "POST", "/api/sync", origin)[0] == 202
    assert call(port, "POST", "/api/sync", origin)[0] == 409          # already running
    for _ in range(50):
        state = json.loads(call(port, "GET", "/api/status")[1])
        if not state["running"]:
            break
        time.sleep(0.1)
    assert state["code"] == 0 and "new 2" in state["log"] and state["finished"]


def test_other_sites_cannot_trigger_a_sync(served):
    port = served
    assert call(port, "POST", "/api/sync", {"Origin": "https://evil.example"})[0] == 403
    assert call(port, "POST", "/api/sync")[0] == 403                    # no Origin: not from a page
    assert call(port, "GET", "/api/status", {"Host": "evil.example"})[0] == 403   # DNS rebinding
    assert json.loads(call(port, "GET", "/api/status")[1])["started"] is None


def test_a_proxy_host_can_be_allowed(tmp_path):
    (tmp_path / "index.html").write_text("runlab", encoding="utf-8")
    server = make_server(tmp_path, tmp_path / "config.toml", port=0,
                         command=[sys.executable, "-c", "print('ok')"], extra_hosts=["pc.tail.ts.net"])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        proxied = {"Host": "pc.tail.ts.net", "Origin": "https://pc.tail.ts.net"}
        assert call(port, "GET", "/", {"Host": "pc.tail.ts.net"})[0] == 200
        assert call(port, "POST", "/api/sync", proxied)[0] == 202
        assert call(port, "GET", "/", {"Host": "other.tail.ts.net"})[0] == 403
    finally:
        server.shutdown()
        server.server_close()


def test_today_is_computed_on_request(served):
    status, body = call(served, "GET", "/api/today")
    assert status == 200 and json.loads(body)["views"][0]["label"] == "now"


@pytest.mark.skipif(sys.platform != "win32", reason="SO_REUSEADDR only shares a bound port on Windows")
def test_a_second_server_cannot_share_the_port(served, tmp_path):
    with pytest.raises(OSError):
        make_server(tmp_path, tmp_path / "config.toml", port=served)

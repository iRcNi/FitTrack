"""GarminFetcher against a fake Personal API served on localhost."""
import base64
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import make_fit, zip_bytes

from runlab.config import load_config
from runlab.ingest.garmin import GarminApiError, GarminFetcher, token_expiry
from runlab.sync import sync

KEY = "test-personal-api-key"
START = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def jwt(exp: float) -> str:
    def b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'none'})}.{b64({'exp': int(exp)})}.sig"


class FakeGarmin:
    def __init__(self, n_activities=5):
        self.activities = [
            {"activityId": 5000 + i, "activityName": f"Run {i} #easy",
             "startTimeGMT": (START + timedelta(days=i)).strftime("%Y-%m-%d %H:%M:%S"),
             "activityType": {"typeKey": "running"}}
            for i in range(n_activities)
        ]
        self.tokens_issued = 0
        self.valid_tokens: set[str] = set()
        self.requests: list[tuple[str, str, dict]] = []
        self.fail_next: list[int] = []          # status codes to return before succeeding
        self.token_lifetime = 24 * 3600

    def handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, status, body=b"", ctype="application/json", headers=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                fake.requests.append(("POST", self.path, dict(self.headers)))
                if self.headers.get("Authorization") != f"ApiKey {KEY}":
                    return self._reply(401, b"bad key")
                fake.tokens_issued += 1
                token = jwt(time.time() + fake.token_lifetime) + str(fake.tokens_issued)
                fake.valid_tokens.add(token)
                self._reply(200, token.encode(), "text/plain")

            def do_GET(self):
                url = urlparse(self.path)
                fake.requests.append(("GET", self.path, dict(self.headers)))
                if fake.fail_next:
                    return self._reply(fake.fail_next.pop(0), b"busy", headers={"Retry-After": "1"})
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Bearer ") or auth[7:] not in fake.valid_tokens:
                    return self._reply(401, b"unauthorized")
                if url.path == "/activitylist-service/activities/search/activities":
                    q = {k: v[0] for k, v in parse_qs(url.query).items()}
                    start, limit = int(q["start"]), int(q["limit"])
                    since = q["startDate"]
                    items = [a for a in reversed(fake.activities) if a["startTimeGMT"][:10] >= since]
                    return self._reply(200, json.dumps(items[start:start + limit]).encode())
                if url.path == "/biometric-service/heartRateZones/v2":
                    return self._reply(200, json.dumps([{
                        "sport": "DEFAULT", "trainingMethod": "HR_RESERVE", "restingHeartRateUsed": 60,
                        "lactateThresholdHeartRateUsed": 170, "maxHeartRateUsed": 190,
                        "zone1Floor": 120, "zone2Floor": 140, "zone3Floor": 152,
                        "zone4Floor": 165, "zone5Floor": 175}]).encode())
                if url.path.startswith("/download-service/files/activity/"):
                    aid = int(url.path.rsplit("/", 1)[1])
                    i = aid - 5000
                    fit = make_fit(start=START + timedelta(days=i), minutes=10)
                    return self._reply(200, zip_bytes(fit, f"{aid}_ACTIVITY.fit"), "application/zip")
                self._reply(404)

        return H


@pytest.fixture
def garmin(monkeypatch):
    fake = FakeGarmin()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TEST_GARMIN_KEY", KEY)
    settings = {"api_key_env": "TEST_GARMIN_KEY", "request_delay_s": 0, "page_size": 2,
                "base_url": f"http://127.0.0.1:{server.server_address[1]}"}
    yield fake, settings
    server.shutdown()


def no_sleep(_):
    pass


def test_token_expiry_reads_jwt_exp():
    assert token_expiry(jwt(1_800_000_000)) == 1_800_000_000
    with pytest.raises(GarminApiError):
        token_expiry("not-a-jwt")


def test_missing_key_is_a_setup_error(monkeypatch):
    monkeypatch.delenv("NOPE_KEY", raising=False)
    with pytest.raises(RuntimeError, match="NOPE_KEY"):
        GarminFetcher({"api_key_env": "NOPE_KEY"})


def test_lists_all_pages_and_reuses_token(garmin):
    fake, settings = garmin
    f = GarminFetcher(settings, sleep=no_sleep)
    refs = list(f.list_activities(START - timedelta(days=1)))
    assert [r.activity_id for r in refs] == ["5004", "5003", "5002", "5001", "5000"]
    assert refs[0].name == "Run 4 #easy" and refs[0].start_time == START + timedelta(days=4)
    assert fake.tokens_issued == 1
    lists = [r for r in fake.requests if r[0] == "GET"]
    assert len(lists) == 3                                   # pages of 2, 2, 1
    q = parse_qs(urlparse(lists[0][1]).query)
    assert q["startDate"] == ["2026-11-30"] and q["limit"] == ["2"]


def test_download_returns_zip(garmin):
    fake, settings = garmin
    data = GarminFetcher(settings, sleep=no_sleep).download_fit("5001")
    assert data[:2] == b"PK"
    get = [r for r in fake.requests if r[0] == "GET"][0]
    assert "application/zip" in get[2]["Accept"]


def test_expired_token_is_renewed_on_401(garmin):
    fake, settings = garmin
    f = GarminFetcher(settings, sleep=no_sleep)
    f.download_fit("5000")
    fake.valid_tokens.clear()                                # server-side revocation
    f.download_fit("5001")
    assert fake.tokens_issued == 2


def test_token_renewed_before_expiry(garmin):
    fake, settings = garmin
    now = [time.time()]
    f = GarminFetcher(settings, sleep=no_sleep, clock=lambda: now[0])
    f.download_fit("5000")
    now[0] += 24 * 3600 - 60                                 # inside the renewal margin
    f.download_fit("5001")
    assert fake.tokens_issued == 2


def test_retries_429_and_5xx_with_backoff(garmin):
    fake, settings = garmin
    fake.fail_next = [429, 503]
    sleeps = []
    f = GarminFetcher(settings, sleep=sleeps.append)
    assert f.download_fit("5000")[:2] == b"PK"
    assert len(sleeps) == 2 and sleeps[0] >= 1


def test_gives_up_after_max_retries(garmin):
    fake, settings = garmin
    fake.fail_next = [503] * 10
    f = GarminFetcher({**settings, "max_retries": 2}, sleep=no_sleep)
    with pytest.raises(GarminApiError, match="503"):
        f.download_fit("5000")


def test_bad_key_fails_clearly(garmin, monkeypatch):
    _, settings = garmin
    monkeypatch.setenv("TEST_GARMIN_KEY", "wrong")
    with pytest.raises(GarminApiError, match="401"):
        GarminFetcher(settings, sleep=no_sleep).download_fit("5000")


def test_full_sync_through_garmin(garmin, workspace):
    fake, settings = garmin
    _, _, cfg_path = workspace
    cfg = load_config(cfg_path)
    since = START - timedelta(days=1)
    first = sync(cfg, GarminFetcher(settings, sleep=no_sleep), since=since)
    assert first.counts() == {"new": 5, "updated": 0, "skipped": 0, "failed": 0}
    downloads = sum(1 for r in fake.requests if "/download-service/" in r[1])
    second = sync(cfg, GarminFetcher(settings, sleep=no_sleep), since=since)
    assert second.skipped == 5
    assert sum(1 for r in fake.requests if "/download-service/" in r[1]) == downloads


def test_sync_command_stores_garmin_zones(garmin, workspace, monkeypatch, capsys):
    _, settings = garmin
    _, _, cfg_path = workspace
    garmin_toml = "\n".join(f"{k} = {json.dumps(v)}" for k, v in settings.items())
    cfg_path.write_text(cfg_path.read_text().replace("[sync]", f"[garmin]\n{garmin_toml}\n[sync]"))
    from runlab.cli import main
    assert main(["--config", str(cfg_path), "sync", "--source", "garmin",
                 "--since", "2026-11-30", "--no-analyze"]) == 0
    assert "zones updated from Garmin: floors [120, 140, 152, 165, 175]" in capsys.readouterr().out
    assert main(["--config", str(cfg_path), "zones"]) == 0
    assert "LTHR 170" in capsys.readouterr().out

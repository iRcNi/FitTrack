"""Nutrition tab: FatSecret client, Garmin daily totals, averages rules, maintenance, server endpoint."""
import io
import json
import threading
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from test_server import call

from runlab import fatsecret, nutrition, weight
from runlab.config import ConfigError, load_config
from runlab.dashboard.build import build_dashboard
from runlab.dashboard.server import make_server
from runlab.store import db

TODAY = date(2026, 12, 24)
KEYS = {"FATSECRET_CONSUMER_KEY": "ck", "FATSECRET_CONSUMER_SECRET": "c&s",
        "FATSECRET_ACCESS_TOKEN": "tok", "FATSECRET_ACCESS_SECRET": "t/s"}


def food_day(kcal, protein=150.0):
    return {"kcal": float(kcal), "protein": protein, "carbs": 200.0, "fat": 80.0}


def api_day(day, kcal="2200"):
    return {"date_int": str((day - date(1970, 1, 1)).days), "calories": kcal, "protein": "143.69",
            "carbohydrate": "257.50", "fat": "61.80"}


def configure(workspace, extra=""):
    root, _, cfg_path = workspace
    (root / "keys.env").write_text("# mine\n" + "".join(f"{k}='{v}'\n" for k, v in KEYS.items()), encoding="utf-8")
    cfg_path.write_text(cfg_path.read_text() + f'[fatsecret]\nenv_file = "keys.env"\n{extra}')
    return load_config(cfg_path)


@pytest.fixture
def cloud(monkeypatch):
    """Fake FatSecret: ``months`` maps "YYYY-MM" to its ``day`` value; ``errors`` are returned first."""
    class Fake:
        def __init__(self):
            self.months, self.errors, self.urls = {}, [], []

        def urlopen(self, req, timeout):
            assert req.get_method() == "GET"
            self.urls.append(req.full_url)
            if self.errors:
                body = {"error": {"code": self.errors.pop(0), "message": "bad key ck tok"}}
            else:
                q = parse_qs(urlsplit(req.full_url).query)
                day = date(1970, 1, 1) + timedelta(days=int(q["date"][0]))
                found = self.months.get(f"{day:%Y-%m}")
                body = {"month": {"day": found} if found else {}}
            return io.BytesIO(json.dumps(body).encode())

    fake = Fake()
    monkeypatch.setattr(fatsecret.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(fatsecret.time, "sleep", lambda _: None)
    return fake


def test_signature_matches_oauthlib():
    query = fatsecret.signed_query(fatsecret.MONTH_URL, {"date": "20811", "format": "json", "x": "a b"}, KEYS,
                                   nonce="abc", timestamp=1700000000)
    assert query.split("oauth_signature=")[1] == "SlwhZoLrkjNl%2BdXmpwZ39dm%2BW6A%3D"
    assert "x=a%20b" in query and "c%26s" not in query


def test_reads_months_back_until_logging_started(cloud):
    cloud.months = {"2026-12": [api_day(date(2026, 12, 10)), {"junk": 1}], "2026-11": api_day(date(2026, 11, 30), "1900")}
    days = fatsecret.fetch_days(KEYS, TODAY)
    assert {d: f["kcal"] for d, f in days.items()} == {date(2026, 12, 10): 2200.0, date(2026, 11, 30): 1900.0}
    assert len(cloud.urls) == 4                                       # Dec, Nov, then two empty months


def test_bad_timestamp_is_retried_and_errors_never_leak_keys(cloud):
    cloud.months = {"2026-12": [api_day(TODAY)]}
    cloud.errors = [6]
    assert TODAY in fatsecret.fetch_days(KEYS, TODAY)
    cloud.errors = [9]
    with pytest.raises(fatsecret.FatSecretError, match="run auth.py") as err:
        fatsecret.fetch_days(KEYS, TODAY)
    assert "tok" not in str(err.value) and "ck" not in str(err.value)


def test_keys_file(workspace):
    cfg = configure(workspace)
    assert fatsecret.enabled(cfg) and fatsecret.load_keys(cfg) == KEYS
    (workspace[0] / "keys.env").write_text("FATSECRET_CONSUMER_KEY=ck\n")
    with pytest.raises(fatsecret.FatSecretError, match="FATSECRET_ACCESS_TOKEN"):
        fatsecret.load_keys(cfg)


def test_diary_is_held_briefly_then_forgotten(cloud, workspace):
    diary = fatsecret.Diary(configure(workspace))
    cloud.months = {"2026-12": [api_day(TODAY)]}
    assert diary.days(TODAY) and diary.days(TODAY)
    n = len(cloud.urls)
    assert n == 3                                                     # the second call came from memory
    diary._forget(diary._at)
    assert diary._days == {} and diary.days(TODAY) and len(cloud.urls) == 2 * n


def summary(day, steps=9000, total=2500.0):
    return {"calendarDate": day.isoformat(), "movement": {"steps": {"goal": 10000, "value": steps}},
            "calories": {"burnedResting": 2100, "burnedActive": total - 2100, "burnedTotal": total}}


class FakeGarmin:
    def __init__(self):
        self.asked = []

    def fetch_daily_summaries(self, start, end):
        self.asked.append((start, end))
        return {"dailySummaries": [summary(start + timedelta(days=i)) for i in range((end - start).days + 1)]
                + [{"calendarDate": "2020-01-01"}]}


def test_garmin_days_first_sync_then_only_the_last_ones(workspace):
    cfg, g = load_config(workspace[2]), FakeGarmin()
    assert nutrition.sync_activity_days(cfg, g, TODAY) == 90
    assert len(g.asked) == 4 and all((b - a).days < 28 for a, b in g.asked)
    g.asked.clear()
    assert nutrition.sync_activity_days(cfg, g, TODAY) == 3 and g.asked == [(TODAY - timedelta(days=2), TODAY)]


def test_compute_leaves_partial_days_out(workspace):
    cfg = configure(workspace)
    nutrition.sync_activity_days(cfg, FakeGarmin(), TODAY)
    conn = db.connect(cfg.db_path)
    weight.store(conn, [weight.WeighIn("me", datetime(2026, 12, 23, 9, tzinfo=timezone.utc), 75.0, None)])
    food = {TODAY: food_day(1500), TODAY - timedelta(days=1): food_day(2600), TODAY - timedelta(days=2): food_day(1000)}
    out = nutrition.compute(conn, cfg, food, TODAY)
    conn.close()
    days = {d["day"]: d for d in out["days"]}
    assert [days[f"2026-12-{n}"]["complete"] for n in (22, 23, 24)] == [False, True, False]
    assert days["2026-12-23"]["burned"] == 2500 and days["2026-12-20"]["kcal"] is None
    assert out["protein_target"] == [120, 165] and out["maintenance"]["ready"] is False


def test_maintenance_recovers_a_known_answer():
    days = [TODAY - timedelta(days=i) for i in range(1, 29)]
    # 2,600 eaten while losing 0.05 kg a day: 385 kcal a day came from the body
    weights = {d: 75 + 0.05 * (TODAY - d).days for d in days}
    eaten = {d: 2600.0 for i, d in enumerate(days) if i % 5}          # every 5th day not logged
    out = nutrition.maintenance(eaten, weights, {d: 2500.0 for d in days}, TODAY)
    assert out["ready"] and abs(out["kcal"] - 2985) <= 5 and out["margin"] <= 10
    assert out["kg_per_week"] == -0.35 and out["garmin"] == 2500
    few = {d: 2600.0 for d in days[:10]}
    assert not nutrition.maintenance(few, weights, {}, TODAY)["ready"]
    short = nutrition.maintenance(eaten, {d: w for d, w in weights.items() if (TODAY - d).days < 15}, {}, TODAY)
    assert not short["ready"] and short["span"] == 13
    assert not nutrition.maintenance({}, {}, {}, TODAY)["ready"]


def test_bad_settings_are_config_errors(workspace):
    with pytest.raises(ConfigError, match="protein"):
        nutrition.settings(configure(workspace, "protein_g_per_kg = [2.2, 1.6]\n"))


def test_tab_flag_and_no_food_in_the_saved_page(workspace):
    html = build_dashboard(configure(workspace)).read_text(encoding="utf-8")
    assert '"nutrition":true' in html and '"kcal":' not in html and "keys.env" not in html


def test_server_endpoint(tmp_path):
    def serve(**kw):
        server = make_server(tmp_path, tmp_path / "config.toml", port=0, **kw)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_address[1]
            return call(port, "GET", "/api/nutrition"), call(port, "GET", "/api/nutrition", {"Host": "evil.example"})[0]
        finally:
            server.shutdown()
            server.server_close()

    (status, body), foreign = serve(nutrition=lambda: {"days": []})
    assert status == 200 and json.loads(body) == {"days": []} and foreign == 403
    assert serve()[0][0] == 404

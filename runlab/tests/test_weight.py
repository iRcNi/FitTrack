"""Eufy weigh-ins: parsing, login token, sync, daily trend."""
import io
import json
import time
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from runlab import weight
from runlab.cli import main
from runlab.config import load_config
from runlab.store import db


def local(day: int, hour: int, minute: int = 0) -> datetime:
    """A local wall-clock time in December 2026, as UTC."""
    return datetime(2026, 12, day, hour, minute).astimezone(timezone.utc)


def record(at: datetime, tenths, fat=None, who="me"):
    return {"customer_id": who, "create_time": int(at.timestamp()), "update_time": 1,
            "scale_data": {"weight": tenths, "body_fat": fat}}


def token(**extra):
    return {"access_token": "tok", "user_id": "u", "expires_at": time.time() + 9999, **extra}


@pytest.fixture
def eufy(monkeypatch):
    """Fake EufyLife cloud; set ``records`` or ``fail``."""
    class Fake:
        records, fail, calls = [], None, []

        def urlopen(self, req, timeout):
            self.calls.append(req)
            if self.fail is not None:
                raise self.fail
            if req.full_url == weight.LOGIN_URL:
                good = json.loads(req.data)["password"] == "pw"
                body = ({"res_code": 1, "access_token": "tok", "user_id": "u", "expires_in": 3600} if good
                        else {"res_code": 0, "message": "wrong password"})
            else:
                assert req.get_header("Token") == "tok" and req.get_header("Uid") == "u"
                body = {"res_code": 1, "data": self.records}
            return io.BytesIO(json.dumps(body).encode())

    fake = Fake()
    fake.calls = []
    monkeypatch.setattr(weight.urllib.request, "urlopen", fake.urlopen)
    return fake


def test_parse_units_and_junk():
    items = weight.parse([record(local(24, 7), 751, 22.3), record(local(23, 7), 750, 0), {"scale_data": None},
                          record(local(22, 7), 0), "junk", record(local(21, 7), None)])
    assert [(w.kg, w.fat_pct) for w in items] == [(75.0, None), (75.1, 22.3)]      # oldest first
    assert items[1].at == local(24, 7) and weight.parse(None) == []


def test_daily_uses_the_first_morning_weigh_in():
    days = weight.daily([(local(23, 0, 24), 75.2, 19.6), (local(23, 7, 31), 75.0, None), (local(23, 7, 32), 75.0, 21.6),
                         (local(23, 20), 76.4, 23.0), (local(24, 1), 76.0, None)])
    assert [(d["day"], d["kg"], d["fat"]) for d in days] == [("2026-12-23", 75.0, 21.6), ("2026-12-24", 76.0, None)]
    assert days[1]["avg"] == 75.5


def test_average_is_by_calendar_days_and_change_needs_two_weeks(workspace):
    conn = db.connect(load_config(workspace[2]).db_path)
    assert weight.summary(conn) is None
    weight.store(conn, [weight.WeighIn("me", local(d, 7), 80.0, None) for d in (1, 2, 3)])
    assert weight.summary(conn)["change"] is None
    weight.store(conn, [weight.WeighIn("me", local(d, 7), 79.0, None) for d in (8, 9, 10)])
    s = weight.summary(conn)
    assert s["days"][-1]["avg"] == 79.0 and s["change"] == -1.0      # 4-10 Dec against 27 Nov-3 Dec
    conn.close()


def test_sync_is_idempotent_and_keeps_other_people_out(eufy, workspace):
    cfg = load_config(workspace[2])
    weight.save_token(cfg, token(profile="me"))
    eufy.records = [record(local(24, 7), 751, 22.3), record(local(24, 8), 601, 30, who="guest")]
    assert weight.sync_weight(cfg) == weight.WeightResult(1, 1)
    eufy.records = [record(local(24, 7), 751)]                       # same weigh-in, body fat missing now
    assert weight.sync_weight(cfg) == weight.WeightResult(0, 1)
    conn = db.connect(cfg.db_path)
    assert [tuple(r) for r in conn.execute("SELECT profile, weight_kg, body_fat_pct FROM weigh_ins")] == [("me", 75.1, 22.3)]
    conn.close()


def test_unknown_profile_is_remembered_or_refused(eufy, workspace):
    cfg = load_config(workspace[2])
    weight.save_token(cfg, token())
    assert weight.sync_weight(cfg).total == 0 and "profile" not in weight.load_token(cfg)
    eufy.records = [record(local(24, 7), 751), record(local(24, 8), 601, who="guest")]
    with pytest.raises(weight.EufyLoginNeeded, match="several people"):
        weight.sync_weight(cfg)
    eufy.records = eufy.records[:1]
    assert weight.sync_weight(cfg).new == 1 and weight.load_token(cfg)["profile"] == "me"


def test_expired_login_says_what_to_do(eufy, workspace):
    cfg = load_config(workspace[2])
    weight.save_token(cfg, token(expires_at=time.time() - 1))
    with pytest.raises(weight.EufyLoginNeeded, match="runlab eufy-login"):
        weight.sync_weight(cfg)
    assert eufy.calls == []
    weight.save_token(cfg, token(profile="me"))
    eufy.fail = urllib.error.HTTPError(weight.DATA_URL, 401, "no", {}, io.BytesIO())
    with pytest.raises(weight.EufyLoginNeeded):
        weight.sync_weight(cfg)


def test_login_command_then_sync(eufy, workspace, monkeypatch, capsys):
    cfg_path = workspace[2]
    cfg = load_config(cfg_path)
    run = lambda *a: main(["--config", str(cfg_path), *a])
    assert run("sync") == 0 and eufy.calls == []                     # not connected: Eufy is never contacted

    answers = iter(["a@b.c", "a@b.c", "2"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda _: "bad")
    assert run("eufy-login") == 2 and not weight.enabled(cfg)
    assert "wrong password" in capsys.readouterr().err

    monkeypatch.setattr("getpass.getpass", lambda _: "pw")
    eufy.records = [record(local(23, 7), 751, 22.3), record(local(24, 8), 601, 30, who="guest")]
    assert run("eufy-login") == 0
    saved = weight.token_path(cfg).read_text()
    assert json.loads(saved)["profile"] == "me" and "pw" not in saved and "a@b.c" not in saved
    html = (cfg.data_dir / "dashboard" / "index.html").read_text(encoding="utf-8")
    assert '"weight":{"days":[{"day":"2026-12-23","kg":75.1' in html and '"tok"' not in html

    eufy.fail = urllib.error.URLError("offline")                     # Eufy down: warn, but finish the sync
    capsys.readouterr()
    assert run("sync") == 1
    out = capsys.readouterr()
    assert "Eufy weight sync failed" in out.err and "dashboard:" in out.out

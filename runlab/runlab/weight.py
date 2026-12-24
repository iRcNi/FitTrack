"""Body weight from a Eufy smart scale, read from the EufyLife cloud.

Eufy has no public API. The requests copy what the EufyLife app sends, following
the MIT-licensed projects sturimcode/eufy-sync and osjayaprakash/eufylife-scale-mcp,
so this can break when Eufy changes something.

``runlab eufy-login`` asks for the password once and stores only the access token
(``data_dir/eufy_token.json``); the password is never written anywhere. When the
token expires, sync says so and the command has to be run again. Without a token
file nothing here runs.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .store import db

log = logging.getLogger("runlab.weight")

LOGIN_URL = "https://home-api.eufylife.com/v1/user/v2/email/login/"
DATA_URL = "https://api.eufylife.com/v1/device/data"
COUNTRY = "US"
HEADERS = {
    "Accept": "*/*", "User-Agent": "EufyLife-Android-3.3.12", "Category": "Health",
    "Language": "en", "Timezone": "UTC", "Country": COUNTRY, "Content-Type": "application/json",
}
# Identifies the EufyLife app itself (the same for everyone), not a personal secret.
APP = {"client_id": "eufy-app", "client_Secret": "8FHf22gaTKu7MZXqz5zytw"}
DEFAULT_TTL_S = 30 * 24 * 3600
TIMEOUT_S = 30

DAY_STARTS_H = 4          # a weigh-in before 04:00 is the night before, not your morning weight
AVG_DAYS = 7
MIN_AVG_DAYS = 3          # weigh-in days both weeks need before a weekly change is shown


class EufyError(RuntimeError):
    pass


class EufyLoginNeeded(EufyError):
    def __init__(self, why: str):
        super().__init__(f"{why}: run `runlab eufy-login`")


@dataclass(frozen=True)
class WeighIn:
    profile: str
    at: datetime              # UTC
    kg: float
    fat_pct: float | None


@dataclass
class WeightResult:
    new: int = 0
    total: int = 0


# ---------------------------------------------------------------- cloud

def _call(url: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={**HEADERS, **headers},
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and body is None:
            raise EufyLoginNeeded("the Eufy login has expired") from None
        raise EufyError(f"Eufy answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise EufyError(f"could not reach Eufy: {exc}") from None
    except ValueError:
        raise EufyError("Eufy's reply was not JSON") from None
    if not isinstance(data, dict):
        raise EufyError("unexpected reply from Eufy")
    code = data.get("res_code")
    if code != 1:
        if code in (401, 403) and body is None:
            raise EufyLoginNeeded("the Eufy login has expired")
        raise EufyError(f"Eufy refused: {data.get('message') or 'no reason given'} (code {code})")
    return data


def login(email: str, password: str) -> dict[str, Any]:
    """{"access_token", "user_id", "expires_at"}; nothing is stored here."""
    data = _call(LOGIN_URL, {}, {**APP, "email": email, "password": password,
                                 "ab": COUNTRY.lower(), "un_subscribe_flag": True})
    token, user = data.get("access_token"), data.get("user_id")
    if not token or not user:
        raise EufyError("Eufy's login reply has no access token")
    ttl = data.get("expires_in")
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
        ttl = DEFAULT_TTL_S
    return {"access_token": str(token), "user_id": str(user), "expires_at": time.time() + ttl}


def fetch(token: dict[str, Any]) -> list[WeighIn]:
    """Every weigh-in on the account, all profiles, oldest first."""
    data = _call(DATA_URL, {"Token": token["access_token"], "Uid": token["user_id"]})
    return parse(data.get("data"))


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse(records: Any) -> list[WeighIn]:
    """Eufy stores weight in units of 0.1 kg. Records without a time or weight are skipped."""
    out = []
    for r in records if isinstance(records, list) else []:
        scale = r.get("scale_data") if isinstance(r, dict) else None
        if not isinstance(scale, dict):
            continue
        # create_time is the weigh-in; Eufy sometimes rewrites update_time in bulk
        when, weight = _num(r.get("create_time")) or _num(r.get("update_time")), _num(scale.get("weight"))
        if not when or not weight or weight <= 0:
            continue
        out.append(WeighIn(str(r.get("customer_id") or ""), datetime.fromtimestamp(int(when), timezone.utc),
                           round(weight / 10, 2), _num(scale.get("body_fat")) or None))
    return sorted(out, key=lambda w: w.at)


# ---------------------------------------------------------------- token file

def token_path(cfg: Config) -> Path:
    return cfg.data_dir / "eufy_token.json"


def save_token(cfg: Config, token: dict[str, Any]) -> None:
    path = token_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(token, fh)
    tmp.replace(path)


def load_token(cfg: Config) -> dict[str, Any]:
    try:
        token = json.loads(token_path(cfg).read_text(encoding="utf-8"))
        ok = all(isinstance(token[k], str) for k in ("access_token", "user_id")) and token["expires_at"] > time.time()
    except (OSError, ValueError, KeyError, TypeError):
        raise EufyLoginNeeded("no usable Eufy login") from None
    if not ok:
        raise EufyLoginNeeded("the Eufy login has expired")
    return token


def enabled(cfg: Config) -> bool:
    return token_path(cfg).is_file()


# ---------------------------------------------------------------- storage

def store(conn: sqlite3.Connection, items: list[WeighIn]) -> int:
    """Upsert; returns how many are new. A later record without body fat keeps the stored one."""
    before = conn.execute("SELECT COUNT(*) FROM weigh_ins").fetchone()[0]
    with conn:
        conn.executemany(
            "INSERT INTO weigh_ins (profile, weighed_at_utc, weight_kg, body_fat_pct, synced_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (profile, weighed_at_utc) DO UPDATE SET weight_kg = excluded.weight_kg, "
            "body_fat_pct = COALESCE(excluded.body_fat_pct, body_fat_pct), synced_at = excluded.synced_at",
            [(w.profile, w.at.isoformat(), w.kg, w.fat_pct, db.now_iso()) for w in items])
    return conn.execute("SELECT COUNT(*) FROM weigh_ins").fetchone()[0] - before


def sync_weight(cfg: Config) -> WeightResult:
    """Fetch the whole history (one small request) and store your profile's weigh-ins."""
    token = load_token(cfg)
    items = fetch(token)
    profile = token.get("profile")
    if profile is None:
        found = {w.profile for w in items}
        if len(found) > 1:
            raise EufyLoginNeeded("several people use this scale and none is chosen")
        if found:                           # first weigh-in since login: remember whose it is
            profile = found.pop()
            save_token(cfg, {**token, "profile": profile})
    mine = [w for w in items if w.profile == profile]
    conn = db.connect(cfg.db_path)
    try:
        return WeightResult(store(conn, mine), len(mine))
    finally:
        conn.close()


# ---------------------------------------------------------------- daily trend

def daily(items: list[tuple[datetime, float, float | None]]) -> list[dict[str, Any]]:
    """One weight per local day with its 7-day average, oldest first.

    The day's weight is the first weigh-in from 04:00 on, so it is comparable from
    day to day. Night weigh-ins count only when the day has nothing else.
    """
    days: dict[date, list[tuple[datetime, float, float | None]]] = {}
    for at, kg, fat in sorted(items, key=lambda x: x[0]):
        local = at.astimezone()
        days.setdefault(local.date(), []).append((local, kg, fat))
    picked: dict[date, tuple[float, float | None]] = {}
    for day, entries in days.items():
        entries = [e for e in entries if e[0].hour >= DAY_STARTS_H] or entries
        picked[day] = (entries[0][1], next((f for _, _, f in entries if f is not None), None))
    out = []
    for day, (kg, fat) in picked.items():
        week = _window(picked, day)
        out.append({"day": day.isoformat(), "kg": kg, "fat": fat, "avg": round(sum(week) / len(week), 2)})
    return out


def _window(picked: dict[date, tuple[float, float | None]], end: date) -> list[float]:
    return [picked[d][0] for i in range(AVG_DAYS) if (d := end - timedelta(days=i)) in picked]


def summary(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Dashboard data: daily weights and the change of the 7-day average over a week."""
    rows = conn.execute("SELECT weighed_at_utc, weight_kg, body_fat_pct FROM weigh_ins").fetchall()
    days = daily([(datetime.fromisoformat(r[0]), r[1], r[2]) for r in rows])
    if not days:
        return None
    picked = {date.fromisoformat(d["day"]): (d["kg"], d["fat"]) for d in days}
    last = max(picked)
    now, before = _window(picked, last), _window(picked, last - timedelta(days=AVG_DAYS))
    change = None
    if min(len(now), len(before)) >= MIN_AVG_DAYS:
        change = round(sum(now) / len(now) - sum(before) / len(before), 2)
    return {"days": days, "change": change}

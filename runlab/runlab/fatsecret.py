"""Daily food totals from your FatSecret diary. Read-only, and never written to disk.

FatSecret's terms allow diary data to be kept for 24 hours at most
(https://platform.fatsecret.com/docs/guides/storable-data), so it is requested when
the Nutrition tab is opened and held in memory for a minute. One request returns
a whole month.

The four keys come from the .env file named by ``[fatsecret] env_file``, which the
FatSecret logger project creates and fills. Requests are signed with OAuth 1.0
(HMAC-SHA1). Error messages never contain keys, tokens or signed URLs.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets as rnd
import threading
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .config import Config

MONTH_URL = "https://platform.fatsecret.com/rest/food-entries/month/v1"
KEYS = ("FATSECRET_CONSUMER_KEY", "FATSECRET_CONSUMER_SECRET", "FATSECRET_ACCESS_TOKEN", "FATSECRET_ACCESS_SECRET")
EPOCH = date(1970, 1, 1)
MAX_MONTHS = 13
EMPTY_MONTHS_STOP = 2        # this many months in a row without food = before you started logging
MEMORY_S = 60
TIMEOUT_S = 20
BAD_TIMESTAMP = 6            # FatSecret sometimes rejects a valid timestamp; a new one works
LOGIN_CODES = {5: "the consumer key was rejected", 8: "the signature was rejected",
               9: "the login was rejected: run auth.py in the FatSecret project again",
               14: "this key has no access to the food diary", 21: "this computer's IP address is not allowed"}


class FatSecretError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def enabled(cfg: Config) -> bool:
    return bool(cfg.fatsecret.get("env_file"))


def load_keys(cfg: Config) -> dict[str, str]:
    path = Path(str(cfg.fatsecret["env_file"])).expanduser()
    path = path if path.is_absolute() else cfg.path.parent / path
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        raise FatSecretError("the file in [fatsecret] env_file could not be read") from None
    found = {}
    for line in text.splitlines():
        name, eq, value = line.strip().removeprefix("export ").partition("=")
        if eq and name.strip() in KEYS:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            found[name.strip()] = value
    missing = [k for k in KEYS if not found.get(k)]
    if missing:
        raise FatSecretError("empty in the FatSecret .env file: " + ", ".join(missing))
    return found


def _q(text: str) -> str:
    return quote(text, safe="-._~")


def signed_query(url: str, params: dict[str, str], keys: dict[str, str], *,
                 nonce: str | None = None, timestamp: int | None = None) -> str:
    """The query string of a GET request, with its OAuth 1.0 signature."""
    full = {**params, "oauth_consumer_key": keys["FATSECRET_CONSUMER_KEY"], "oauth_token": keys["FATSECRET_ACCESS_TOKEN"],
            "oauth_nonce": nonce or rnd.token_hex(16), "oauth_signature_method": "HMAC-SHA1",
            "oauth_timestamp": str(timestamp if timestamp is not None else int(time.time())), "oauth_version": "1.0"}
    query = "&".join(f"{k}={v}" for k, v in sorted((_q(k), _q(v)) for k, v in full.items()))
    base = f"GET&{_q(url)}&{_q(query)}"
    key = f"{_q(keys['FATSECRET_CONSUMER_SECRET'])}&{_q(keys['FATSECRET_ACCESS_SECRET'])}"
    signature = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return f"{query}&oauth_signature={_q(signature)}"


def _get(url: str, params: dict[str, str], keys: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(f"{url}?{signed_query(url, params, keys)}", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        if not body.lstrip().startswith(b"{"):
            raise FatSecretError(f"FatSecret answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise FatSecretError(f"could not reach FatSecret ({type(exc).__name__})") from None
    try:
        data = json.loads(body)
    except ValueError:
        raise FatSecretError("FatSecret's reply was not JSON") from None
    if not isinstance(data, dict):
        raise FatSecretError("unexpected reply from FatSecret")
    if data.get("error"):
        # FatSecret's own text can echo keys, so only the code and our words are shown
        try:
            code = int(data["error"]["code"])
        except (KeyError, TypeError, ValueError):
            code = None
        raise FatSecretError(f"FatSecret error {code}: {LOGIN_CODES.get(code, 'request refused')}", code)
    return data


def parse_month(data: dict[str, Any]) -> dict[date, dict[str, float]]:
    days = (data.get("month") or {}).get("day") or []
    out = {}
    for d in days if isinstance(days, list) else [days]:      # one day comes as a bare object
        try:
            out[EPOCH + timedelta(days=int(d["date_int"]))] = {
                "kcal": float(d["calories"]), "protein": float(d.get("protein") or 0),
                "carbs": float(d.get("carbohydrate") or 0), "fat": float(d.get("fat") or 0)}
        except (KeyError, TypeError, ValueError):
            continue
    return out


def fetch_days(keys: dict[str, str], today: date) -> dict[date, dict[str, float]]:
    """Every logged day of the last 13 months at most, newest month first."""
    out: dict[date, dict[str, float]] = {}
    month, empty = today, 0
    for _ in range(MAX_MONTHS):
        params = {"date": str((month - EPOCH).days), "format": "json"}
        for attempt in range(3):
            try:
                found = parse_month(_get(MONTH_URL, params, keys))
                break
            except FatSecretError as exc:
                if exc.code != BAD_TIMESTAMP or attempt == 2:
                    raise
                time.sleep(1 + attempt)
        out.update(found)
        empty = 0 if found else empty + 1
        if empty >= EMPTY_MONTHS_STOP:
            break
        month = month.replace(day=1) - timedelta(days=1)
    return out


class Diary:
    """The food diary for a running server: fetched on demand, kept in memory for a minute."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.lock = threading.Lock()
        self._at = float("-inf")
        self._today: date | None = None
        self._days: dict[date, dict[str, float]] = {}

    def days(self, today: date | None = None) -> dict[date, dict[str, float]]:
        today = today or date.today()
        with self.lock:
            if self._today != today or time.monotonic() - self._at > MEMORY_S:
                self._days = {}
                self._days = fetch_days(load_keys(self.cfg), today)
                self._today, self._at = today, time.monotonic()
                drop = threading.Timer(MEMORY_S, self._forget, [self._at])   # an idle server keeps nothing
                drop.daemon = True
                drop.start()
            return self._days

    def _forget(self, at: float) -> None:
        with self.lock:
            if self._at == at:
                self._days, self._at = {}, float("-inf")

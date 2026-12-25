"""Garmin Connect Personal API fetcher.

Flow (from Garmin's reference client, github.com/garmin/connect-personal-api-python):

1. POST {base}/personalapitoken-service/personal-api/personal-api-key/token
   with ``Authorization: ApiKey <key>``. The body is the access token itself
   (a JWT, not JSON); its ``exp`` claim says when it expires (at most 24 h,
   no refresh tokens: just ask for a new one).
2. Data requests send ``Authorization: Bearer <token>``.
   * list:     GET /activitylist-service/activities/search/activities
               ?start=<offset>&limit=<n>&startDate=YYYY-MM-DD&endDate=YYYY-MM-DD
   * FIT file: GET /download-service/files/activity/<id>  (ZIP around the .fit)

Garmin documents no rate limits, so requests are paced (``request_delay_s``)
and 429 / 5xx responses are retried with backoff. A 401 gets one fresh token.
Only the standard library is used.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

from .fetchers import ActivityRef

log = logging.getLogger("runlab.garmin")

DEFAULT_BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
LIST_PATH = "/activitylist-service/activities/search/activities"
DOWNLOAD_PATH = "/download-service/files/activity/{activity_id}"
HR_ZONES_PATH = "/biometric-service/heartRateZones/v2"
ZIP_ACCEPT ="application/zip, application/x-zip-compressed, application/octet-stream"
SLEEP_PATH = "/sleep-service/sleep/dailySleepSummariesByDate"
HRV_PATH = "/hrv-service/hrv/daily/{start}/{end}"
DAILY_HR_PATH = "/wellness-service/wellness/dailyHeartRate"
DAILY_SUMMARIES_PATH = "/usersummary-service/v2/dailysummaries"
BODY_BATTERY_PATH = "/wellness-service/wellness/bodyBattery/reports/daily"

TOKEN_MARGIN_S = 300          # renew a token this long before it expires
MAX_PAGES = 10_000            # safety stop if the API keeps returning full pages
RETRY_STATUSES = {429, 500, 502, 503, 504}


class GarminApiError(RuntimeError):
    def __init__(self, status: int | None, method: str, url: str, body: str = ""):
        self.status = status
        detail = f" {body[:300]}" if body else ""
        super().__init__(f"Garmin API {method} {url} failed ({status or 'network error'}){detail}")


def token_expiry(token: str) -> float:
    """Epoch seconds from the JWT ``exp`` claim (signature not checked)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, ValueError, TypeError) as exc:
        raise GarminApiError(None, "POST", TOKEN_PATH,
                             f"token response is not a JWT with an exp claim ({exc})") from exc


def _setting(settings: dict[str, Any], key: str, default, cast, minimum=0):
    value = settings.get(key, default)
    try:
        value = cast(value)
    except (TypeError, ValueError):
        raise RuntimeError(f"[garmin] {key} must be a number, got {value!r}") from None
    if value < minimum:
        raise RuntimeError(f"[garmin] {key} must be >= {minimum}, got {value!r}")
    return value


class GarminFetcher:
    """Fetcher for the Garmin Connect Personal API (see module docstring)."""
    name = "garmin"

    def __init__(self, settings: dict[str, Any], *,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time):
        env = settings.get("api_key_env", "GARMIN_API_KEY")
        self.api_key = (os.environ.get(env) or "").strip()
        if not self.api_key:
            raise RuntimeError(f"environment variable {env} is not set "
                               "(create a key at Garmin Connect > Settings > Personal API Key)")
        self.base_url = str(settings.get("base_url", DEFAULT_BASE_URL)).rstrip("/")
        self.page_size = _setting(settings, "page_size", 100, int, 1)
        self.request_delay_s = _setting(settings, "request_delay_s", 1.0, float, 0)
        self.timeout_s = _setting(settings, "timeout_s", 60.0, float, 1)
        self.max_retries = _setting(settings, "max_retries", 5, int, 0)
        self._sleep = sleep
        self._clock = clock
        self._token: str | None = None
        self._token_expires = 0.0
        self._last_request = 0.0

    # ---- auth -------------------------------------------------------------

    def _bearer(self, force: bool = False) -> str:
        if force or self._token is None or self._clock() > self._token_expires - TOKEN_MARGIN_S:
            body = self._send("POST", TOKEN_PATH, {"Accept": "*/*",
                                                   "Authorization": f"ApiKey {self.api_key}"})
            token = body.decode("utf-8", "replace").strip()
            self._token_expires = token_expiry(token)
            self._token = token
            log.info("obtained Garmin access token (expires %s)",
                     datetime.fromtimestamp(self._token_expires, timezone.utc).isoformat(timespec="minutes"))
        return self._token

    # ---- HTTP -------------------------------------------------------------

    def _send(self, method: str, path: str, headers: dict[str, str],
              params: dict[str, Any] | None = None) -> bytes:
        """One request with pacing and retries on 429/5xx/network errors. Raises GarminApiError."""
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(self.max_retries + 1):
            wait = self._last_request + self.request_delay_s - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._last_request = self._clock()
            req = urllib.request.Request(url, method=method, headers=headers,
                                         data=b"" if method == "POST" else None)
            retry_after = None
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                if exc.code not in RETRY_STATUSES or attempt == self.max_retries:
                    raise GarminApiError(exc.code, method, url, body) from None
                retry_after = exc.headers.get("Retry-After")
                reason = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == self.max_retries:
                    raise GarminApiError(None, method, url, str(exc)) from None
                reason = type(exc).__name__
            delay = min(2 ** attempt * 5.0, 300.0)
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
            log.warning("%s on %s, retry %d/%d in %.0fs", reason, path, attempt + 1, self.max_retries, delay)
            self._sleep(delay)
        raise AssertionError("unreachable")

    def _get(self, path: str, params: dict[str, Any] | None = None,
             accept: str = "application/json") -> bytes:
        for fresh in (False, True):
            headers = {"Accept": accept, "Authorization": f"Bearer {self._bearer(force=fresh)}"}
            try:
                return self._send("GET", path, headers, params)
            except GarminApiError as exc:
                if exc.status != 401 or fresh:
                    raise
                log.info("token rejected (401), getting a new one")
        raise AssertionError("unreachable")

    # ---- Fetcher protocol -------------------------------------------------

    def list_activities(self, since: datetime) -> Iterable[ActivityRef]:
        """All activities from ``since`` (UTC) to today, newest first, page by page.

        The end date is tomorrow so a run started after local midnight but
        before UTC midnight is not missed. Extra older/newer items are harmless.
        """
        since_utc = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
        start_date = since_utc.astimezone(timezone.utc).date()
        end_date = datetime.fromtimestamp(self._clock(), timezone.utc).date() + timedelta(days=1)
        seen: set[str] = set()
        offset = 0
        for _ in range(MAX_PAGES):
            params = {"start": offset, "limit": self.page_size,
                      "startDate": start_date.isoformat(), "endDate": end_date.isoformat()}
            page = _activity_items(json.loads(self._get(LIST_PATH, params) or b"[]"))
            for item in page:
                ref = _to_ref(item)
                if ref is None:
                    log.warning("skipping list item without activityId: %s", str(item)[:200])
                elif ref.activity_id not in seen:  # pages can shift if a run is uploaded mid-sync
                    seen.add(ref.activity_id)
                    yield ref
            if len(page) < self.page_size:
                return
            offset += len(page)
        log.warning("stopped listing after %d pages", MAX_PAGES)

    def fetch_hr_zones(self) -> Any:
        """Raw heart-rate zone settings from the user's Garmin profile (a JSON list)."""
        return json.loads(self._get(HR_ZONES_PATH) or b"null")

    # ---- wellness (sleep, HRV, resting HR, Body Battery) ---------------------

    def fetch_sleep(self, start: date, end: date) -> Any:
        """Nightly sleep summaries (list), keyed by the morning's calendarDate."""
        return json.loads(self._get(SLEEP_PATH, {"startDate": start.isoformat(), "endDate": end.isoformat()})
                          or b"null")

    def fetch_hrv(self, start: date, end: date) -> Any:
        """{"hrvSummaries": [...]} with last-night average, weekly average, baseline band and status."""
        return json.loads(self._get(HRV_PATH.format(start=start.isoformat(), end=end.isoformat())) or b"null")

    def fetch_resting_hr(self, day: date) -> Any:
        """One day's heart-rate summary, including restingHeartRate and the 7-day average."""
        return json.loads(self._get(DAILY_HR_PATH, {"date": day.isoformat()}) or b"null")

    def fetch_body_battery(self, start: date, end: date) -> Any:
        """Daily Body Battery reports (list): charged, drained and timestamped levels."""
        return json.loads(self._get(BODY_BATTERY_PATH, {"startDate": start.isoformat(), "endDate": end.isoformat()})
                          or b"null")

    def fetch_daily_summaries(self, start: date, end: date) -> Any:
        """Whole-day totals per day: steps, resting / active / total calories and more."""
        return json.loads(self._get(DAILY_SUMMARIES_PATH, {"startDate": start.isoformat(), "endDate": end.isoformat()})
                          or b"null")

    def download_fit(self, activity_id: str) -> bytes:
        """The original activity file (a ZIP around the .fit; the sync engine unwraps it)."""
        if not activity_id.isascii() or not activity_id.isdecimal():
            raise ValueError(f"Garmin activity IDs are numeric, got {activity_id!r}")
        data = self._get(DOWNLOAD_PATH.format(activity_id=activity_id), accept=ZIP_ACCEPT)
        if not data:
            raise GarminApiError(200, "GET", DOWNLOAD_PATH.format(activity_id=activity_id),
                                 "empty file response")
        return data


def _activity_items(payload: Any) -> list[dict[str, Any]]:
    """The list endpoint returns a JSON array; tolerate a wrapping object too."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("activityList", "activities", "results", "items"):
            if isinstance(payload.get(key), list):
                return [x for x in payload[key] if isinstance(x, dict)]
        return []
    raise GarminApiError(200, "GET", LIST_PATH, f"unexpected list response: {str(payload)[:200]}")


def _to_ref(item: dict[str, Any]) -> ActivityRef | None:
    raw_id = item.get("activityId", item.get("id"))
    if raw_id is None or not str(raw_id).isdecimal():
        return None
    return ActivityRef(activity_id=str(raw_id), summary=item, start_time=_start_time(item))


def _start_time(item: dict[str, Any]) -> datetime | None:
    """Best-effort UTC start from the summary (only used for logging)."""
    ms = item.get("beginTimestamp")
    if isinstance(ms, (int, float)):
        return datetime.fromtimestamp(ms / 1000, timezone.utc)
    gmt = item.get("startTimeGMT")
    if isinstance(gmt, str):
        try:
            return datetime.fromisoformat(gmt.replace(" ", "T")).replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


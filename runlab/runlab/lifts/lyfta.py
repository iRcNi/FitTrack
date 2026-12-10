"""Lyfta personal API client (https://my.lyfta.app/openapi.json).

* Auth: ``Authorization: Bearer <api key>``; the key lives in the environment
  variable named by ``[lyfta] api_key_env`` (default LYFTA_API_KEY).
* GET /api/v1/workouts?limit=1..100&page=N[&from=YYYY-MM-DD&to=YYYY-MM-DD]
  returns detailed workouts (exercises and sets), with ``total_pages``.
* GET /api/v1/templates (cards) and /api/v1/templates/{id} (``data.exercises[]``
  with ``exercise_id``, ``excercise_name``, ``sets[]``): your saved workouts.
* GET /api/v1/exercises/library?search=<name> (``data.results[]``): the whole
  catalogue, with the same muscle-id fields as /api/v1/exercises.
* Limits: 60 requests/minute and 5,000/day, so requests are paced at
  ``request_delay_s`` (default 1.1 s) and 429 / 5xx are retried with backoff.

Numbers arrive as strings ("80", ""); parsing happens in ``store.py``.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any, Callable, Iterator

log = logging.getLogger("runlab.lyfta")

DEFAULT_BASE_URL = "https://my.lyfta.app"
EXERCISES_PATH = "/api/v1/exercises"
WORKOUTS_PATH = "/api/v1/workouts"
TEMPLATES_PATH = "/api/v1/templates"
LIBRARY_PATH = "/api/v1/exercises/library"
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_PAGES = 5000


class LyftaApiError(RuntimeError):
    def __init__(self, status: int | None, url: str, body: str = ""):
        self.status = status
        hint = " (check the key: a newly generated key replaces the old one)" if status == 401 else ""
        super().__init__(f"Lyfta API GET {url} failed ({status or 'network error'}){hint}"
                         + (f" {body[:300]}" if body else ""))


def _number(settings: dict[str, Any], key: str, default: float, minimum: float) -> float:
    try:
        value = float(settings.get(key, default))
    except (TypeError, ValueError):
        raise RuntimeError(f"[lyfta] {key} must be a number") from None
    if value < minimum:
        raise RuntimeError(f"[lyfta] {key} must be >= {minimum}")
    return value


class LyftaClient:
    name = "lyfta"

    def __init__(self, settings: dict[str, Any], *,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        env = settings.get("api_key_env", "LYFTA_API_KEY")
        self.api_key = (os.environ.get(env) or "").strip()
        if not self.api_key:
            raise RuntimeError(f"environment variable {env} is not set "
                               "(create a key at https://my.lyfta.app/community/api)")
        self.base_url = str(settings.get("base_url", DEFAULT_BASE_URL)).rstrip("/")
        self.page_size = int(_number(settings, "page_size", 100, 1))
        self.request_delay_s = _number(settings, "request_delay_s", 1.1, 0)
        self.timeout_s = _number(settings, "timeout_s", 60, 1)
        self.max_retries = int(_number(settings, "max_retries", 5, 0))
        self._sleep, self._clock = sleep, clock
        self._last = 0.0

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = self.base_url + path + ("?" + urllib.parse.urlencode(params) if params else "")
        for attempt in range(self.max_retries + 1):
            wait = self._last + self.request_delay_s - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._last = self._clock()
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.api_key}",
                                                       "Accept": "application/json", "User-Agent": "runlab"})
            retry_after = None
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    body = resp.read()
                    return json.loads(body) if body else None
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")
                if exc.code not in RETRY_STATUSES or attempt == self.max_retries:
                    raise LyftaApiError(exc.code, url, text) from None
                retry_after = exc.headers.get("Retry-After")
                reason = f"HTTP {exc.code}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == self.max_retries:
                    raise LyftaApiError(None, url, str(exc)) from None
                reason = type(exc).__name__
            except json.JSONDecodeError as exc:
                raise LyftaApiError(200, url, f"response is not JSON: {exc}") from None
            delay = min(2 ** attempt * 5.0, 300.0)
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
            log.warning("%s on %s, retry %d/%d in %.0fs", reason, path, attempt + 1, self.max_retries, delay)
            self._sleep(delay)
        raise AssertionError("unreachable")

    def workouts(self, since: date | None = None) -> Iterator[dict[str, Any]]:
        """Every workout performed on or after ``since`` (all history when None)."""
        params: dict[str, Any] = {"limit": self.page_size}
        if since is not None:
            params["from"] = since.isoformat()
            params["to"] = (date.today() + timedelta(days=1)).isoformat()   # UTC days; covers late-evening lifts
        seen: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            payload = self.get(WORKOUTS_PATH, {**params, "page": page}) or {}
            if not isinstance(payload, dict) or not isinstance(payload.get("workouts"), list):
                raise LyftaApiError(200, WORKOUTS_PATH, f"unexpected response: {str(payload)[:200]}")
            for w in payload["workouts"]:
                wid = str(w.get("id") or "") if isinstance(w, dict) else ""
                if wid and wid not in seen:
                    seen.add(wid)
                    yield w
            total = payload.get("total_pages")
            if not payload["workouts"] or (isinstance(total, int) and page >= total):
                return
        log.warning("stopped after %d pages", MAX_PAGES)

    def exercises(self) -> list[dict[str, Any]]:
        """The exercises you have used, with Lyfta's body-part and muscle ids."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            payload = self.get(EXERCISES_PATH, {"limit": self.page_size, "page": page}) or {}
            items = payload.get("exercises") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise LyftaApiError(200, EXERCISES_PATH, f"unexpected response: {str(payload)[:200]}")
            fresh = [e for e in items if isinstance(e, dict) and e.get("id") is not None
                     and str(e["id"]) not in seen]
            seen.update(str(e["id"]) for e in fresh)
            out.extend(fresh)
            if len(items) < self.page_size or not fresh:     # last page, or a server that ignores `page`
                return out
        return out

    def templates(self) -> list[dict[str, Any]]:
        """Your saved workouts (cards: id, title, exercise_count, date_created, date_updated)."""
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            payload = self.get(TEMPLATES_PATH, {"limit": self.page_size, "page": page}) or {}
            items = payload.get("templates") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise LyftaApiError(200, TEMPLATES_PATH, f"unexpected response: {str(payload)[:200]}")
            out.extend(t for t in items if isinstance(t, dict) and t.get("id") is not None)
            total = payload.get("total_pages")
            if not items or not isinstance(total, int) or page >= total:
                return out
        return out

    def template(self, template_id: str) -> dict[str, Any]:
        """One saved workout with its exercises and planned sets."""
        payload = self.get(f"{TEMPLATES_PATH}/{template_id}") or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("exercises"), list):
            raise LyftaApiError(200, TEMPLATES_PATH, f"unexpected response: {str(payload)[:200]}")
        return data

    def find_exercise(self, exercise_id: str, name: str | None) -> dict[str, Any] | None:
        """Catalogue entry for an exercise you have not performed yet (searched by name, matched by id)."""
        if not name:
            return None
        for offset in range(0, 300, 100):
            payload = self.get(LIBRARY_PATH, {"search": name, "limit": 100, "offset": offset}) or {}
            data = payload.get("data") if isinstance(payload, dict) else None
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                return None
            for item in results:
                if isinstance(item, dict) and str(item.get("id")) == str(exercise_id):
                    return item
            if not (data.get("pagination") or {}).get("hasMore"):
                return None
        return None

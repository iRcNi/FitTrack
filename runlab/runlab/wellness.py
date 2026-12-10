"""Daily wellness from Garmin: sleep, HRV, resting heart rate and Body Battery.

One row per local calendar day in ``wellness_days`` (the morning a night ends on).
Every field is optional: a night without the watch, a day without HRV, or a
response shape Garmin changes just leaves that column empty. Re-syncing a day
replaces it, so late-arriving values (Garmin finalises sleep after waking) land.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .config import Config
from .store import db

log = logging.getLogger("runlab.wellness")

FIRST_SYNC_DAYS = 28      # enough for 4-week comparisons on day one
OVERLAP_DAYS = 2          # re-read the last days: sleep and Body Battery are finalised late

COLUMNS = ("sleep_s", "deep_s", "rem_s", "awake_s", "sleep_score", "sleep_need_s", "sleep_end_utc",
           "hrv_night", "hrv_week", "hrv_low", "hrv_high", "hrv_status", "rhr", "rhr_7d",
           "bb_high", "bb_last", "bb_last_utc", "bb_charged", "bb_drained")


@dataclass
class WellnessResult:
    days: int = 0
    errors: list[str] = field(default_factory=list)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _get(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _ms_iso(value: Any) -> str | None:
    v = _num(value)
    return datetime.fromtimestamp(v / 1000, timezone.utc).isoformat() if v else None


def parse_sleep(items: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for s in items if isinstance(items, list) else []:
        day = _get(s, "calendarDate")
        if not isinstance(day, str) or not _num(s.get("sleepTimeSeconds")):
            continue
        need_min = _num(_get(s, "sleepNeed", "actual")) or _num(_get(s, "sleepNeed", "baseline"))
        out[day] = {"sleep_s": _num(s.get("sleepTimeSeconds")), "deep_s": _num(s.get("deepSleepSeconds")),
                    "rem_s": _num(s.get("remSleepSeconds")), "awake_s": _num(s.get("awakeSleepSeconds")),
                    "sleep_score": _num(_get(s, "sleepScores", "overall", "value")),
                    "sleep_need_s": need_min * 60 if need_min else None,
                    "sleep_end_utc": _ms_iso(s.get("sleepEndTimestampGMT"))}
    return out


def parse_hrv(payload: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for h in _get(payload, "hrvSummaries") or []:
        day = _get(h, "calendarDate")
        if not isinstance(day, str):
            continue
        out[day] = {"hrv_night": _num(h.get("lastNightAvg")), "hrv_week": _num(h.get("weeklyAvg")),
                    "hrv_low": _num(_get(h, "baseline", "balancedLow")),
                    "hrv_high": _num(_get(h, "baseline", "balancedUpper")),
                    "hrv_status": h.get("status") if isinstance(h.get("status"), str) else None}
    return out


def parse_resting_hr(payload: Any) -> dict[str, dict[str, Any]]:
    day = _get(payload, "calendarDate")
    if not isinstance(day, str):
        return {}
    return {day: {"rhr": _num(payload.get("restingHeartRate")),
                  "rhr_7d": _num(payload.get("lastSevenDaysAvgRestingHeartRate"))}}


def parse_body_battery(items: Any) -> dict[str, dict[str, Any]]:
    out = {}
    for b in items if isinstance(items, list) else []:
        day = _get(b, "date") or _get(b, "calendarDate")
        if not isinstance(day, str):
            continue
        levels = [(p[0], p[1]) for p in b.get("bodyBatteryValuesArray") or []
                  if isinstance(p, list) and len(p) >= 2 and _num(p[0]) and _num(p[1]) is not None]
        last = max(levels, key=lambda p: p[0]) if levels else None
        out[day] = {"bb_high": max((_num(v) for _, v in levels), default=None),
                    "bb_last": _num(last[1]) if last else None, "bb_last_utc": _ms_iso(last[0]) if last else None,
                    "bb_charged": _num(b.get("charged")), "bb_drained": _num(b.get("drained"))}
    return out


def window(conn: sqlite3.Connection, today: date) -> date:
    latest = conn.execute("SELECT MAX(day) FROM wellness_days").fetchone()[0]
    if latest is None:
        return today - timedelta(days=FIRST_SYNC_DAYS - 1)
    return min(date.fromisoformat(latest), today) - timedelta(days=OVERLAP_DAYS)


def sync_wellness(cfg: Config, fetcher: Any, today: date | None = None) -> WellnessResult:
    """Fetch the days since the last stored one (first time: 4 weeks) and upsert them.

    Each source is fetched on its own, so one failing (e.g. no HRV on this watch)
    never loses the others.
    """
    today = today or date.today()
    result = WellnessResult()
    conn = db.connect(cfg.db_path)
    try:
        start = window(conn, today)
        days: dict[str, dict[str, Any]] = {}
        raw: dict[str, dict[str, bool]] = {}           # which sources answered for each day

        def merge(source: str, parsed: dict[str, dict[str, Any]]) -> None:
            for day, values in parsed.items():
                days.setdefault(day, {}).update({k: v for k, v in values.items() if v is not None})
                raw.setdefault(day, {})[source] = True

        for source, call in (("sleep", lambda: parse_sleep(fetcher.fetch_sleep(start, today))),
                             ("hrv", lambda: parse_hrv(fetcher.fetch_hrv(start, today))),
                             ("body_battery", lambda: parse_body_battery(fetcher.fetch_body_battery(start, today)))):
            try:
                merge(source, call())
            except Exception as exc:
                result.errors.append(f"{source}: {exc}")
                log.warning("wellness %s failed: %s", source, exc)
        d = start
        while d <= today:
            try:
                merge("resting_hr", parse_resting_hr(fetcher.fetch_resting_hr(d)))
            except Exception as exc:
                result.errors.append(f"resting hr {d}: {exc}")
                log.warning("resting HR %s failed: %s", d, exc)
            d += timedelta(days=1)

        now = db.now_iso()
        with conn:
            for day, values in sorted(days.items()):
                if day < start.isoformat() or day > today.isoformat():
                    continue
                old = conn.execute("SELECT * FROM wellness_days WHERE day = ?", (day,)).fetchone()
                merged = {c: (old[c] if old else None) for c in COLUMNS}
                merged.update(values)
                conn.execute(
                    f"INSERT OR REPLACE INTO wellness_days (day, {', '.join(COLUMNS)}, raw_json, synced_at) "
                    f"VALUES (?, {', '.join('?' for _ in COLUMNS)}, ?, ?)",
                    (day, *[merged[c] for c in COLUMNS], json.dumps(sorted(raw.get(day, {}))), now))
                result.days += 1
    finally:
        conn.close()
    return result


def recent(conn: sqlite3.Connection, days: int = 28, today: date | None = None) -> list[dict[str, Any]]:
    """Stored wellness rows for the last ``days`` days, oldest first."""
    since = ((today or date.today()) - timedelta(days=days - 1)).isoformat()
    return [{k: r[k] for k in ("day", *COLUMNS)}
            for r in conn.execute("SELECT * FROM wellness_days WHERE day >= ? ORDER BY day", (since,))]

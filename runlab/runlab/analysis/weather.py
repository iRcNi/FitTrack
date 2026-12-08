"""Weather during a run, from Open-Meteo (free, no key).

The watch has no air-temperature sensor, so heat is looked up for the run's
start position and time. Only coordinates rounded to ``COORD_DECIMALS``
(about 1 km) and the dates are sent.

* Runs older than ``ARCHIVE_LAG_DAYS``: ERA5 archive API (reanalysis).
* Recent runs: the forecast API, which also serves the past ~3 months.

Values are hourly; they are interpolated linearly and averaged over the run.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

log = logging.getLogger("runlab.weather")

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_LAG_DAYS = 7
FORECAST_PAST_DAYS = 90
COORD_DECIMALS = 2
HOURLY = {  # Open-Meteo variable -> stored column
    "temperature_2m": "temp_c",
    "dew_point_2m": "dew_point_c",
    "relative_humidity_2m": "humidity_pct",
    "apparent_temperature": "apparent_temp_c",
    "wind_speed_10m": "wind_kph",
}

HttpGet = Callable[[str], bytes]


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "runlab", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


class WeatherError(RuntimeError):
    pass


def _url(base: str, lat: float, lon: float, start: datetime, end: datetime) -> str:
    params = {
        "latitude": f"{lat:.{COORD_DECIMALS}f}",
        "longitude": f"{lon:.{COORD_DECIMALS}f}",
        "start_date": start.date().isoformat(),
        "end_date": (end + timedelta(hours=1)).date().isoformat(),
        "hourly": ",".join(HOURLY),
        "timezone": "GMT",
        "wind_speed_unit": "kmh",
    }
    return f"{base}?{urllib.parse.urlencode(params)}"


def _average(payload: dict[str, Any], start: datetime, end: datetime) -> dict[str, float] | None:
    hourly = payload.get("hourly") or {}
    times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in hourly.get("time", [])]
    if not times:
        return None
    # sample every 5 min across the run, interpolating between hourly values
    samples, t = [], start
    while t <= end:
        samples.append(t)
        t += timedelta(minutes=5)
    out: dict[str, float] = {}
    for var, col in HOURLY.items():
        values = hourly.get(var) or []
        acc = []
        for s in samples:
            i = next((k for k in range(len(times) - 1) if times[k] <= s <= times[k + 1]), None)
            if i is None or i + 1 >= len(values) or values[i] is None or values[i + 1] is None:
                continue
            frac = (s - times[i]).total_seconds() / 3600.0
            acc.append(values[i] + (values[i + 1] - values[i]) * frac)
        if len(acc) < max(1, len(samples) // 2):
            return None                      # mostly missing: treat as unavailable
        out[col] = round(sum(acc) / len(acc), 1)
    return out


def lookup(lat: float, lon: float, start: datetime, end: datetime, *,
           now: datetime | None = None, http_get: HttpGet = _http_get,
           archive_url: str = ARCHIVE_URL, forecast_url: str = FORECAST_URL) -> dict[str, Any]:
    """Average weather over [start, end] (UTC) at the given position.

    Returns the HOURLY columns plus ``source``, ``lat`` and ``lon`` (rounded).
    Raises WeatherError if no source has data for that time.
    """
    now = now or datetime.now(timezone.utc)
    age_days = (now - end).total_seconds() / 86400
    sources = []
    if age_days > ARCHIVE_LAG_DAYS - 2:
        sources.append(("open-meteo-archive", archive_url))
    if age_days < FORECAST_PAST_DAYS:
        sources.append(("open-meteo-forecast", forecast_url))
    problems = []
    for name, base in sources:
        url = _url(base, lat, lon, start, end)
        try:
            payload = json.loads(http_get(url))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            problems.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        if isinstance(payload, dict) and payload.get("error"):
            problems.append(f"{name}: {payload.get('reason', 'error')}")
            continue
        values = _average(payload if isinstance(payload, dict) else {}, start, end)
        if values is None:
            problems.append(f"{name}: no data for that time")
            continue
        return {**values, "source": name,
                "lat": round(lat, COORD_DECIMALS), "lon": round(lon, COORD_DECIMALS)}
    raise WeatherError("; ".join(problems) or "run too recent or too old for any weather source")

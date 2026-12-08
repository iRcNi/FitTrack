"""Heart-rate zones: where they come from and which set applies to a run.

Zones are five floors (bpm): zone N starts at floor N. Below the zone-1 floor
is zone 0 ("below zone 1").

Sources, in order of precedence:
  1. config ``[athlete] hr_zone_floors = [z1, z2, z3, z4, z5]``
  2. config ``[athlete] lthr``: Friel's running zones (% of LTHR):
     z1 75 %, z2 85 %, z3 90 %, z4 95 %, z5 100 %
  3. Garmin Connect (``/biometric-service/heartRateZones/v2``), stored in the
     ``hr_zones`` table on every Garmin sync whenever they change. A run uses
     the set that was current at its start; runs older than the first fetch use
     the oldest set.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from ..config import ConfigError
from ..store import db

FRIEL_LTHR_PCT = (0.75, 0.85, 0.90, 0.95, 1.00)


@dataclass(frozen=True)
class Zones:
    floors: tuple[int, int, int, int, int]
    source: str                 # "config:floors", "config:lthr" or "garmin"
    lthr: int | None = None
    max_hr: int | None = None
    resting_hr: int | None = None
    method: str | None = None

    @property
    def key(self) -> str:
        """Identifies the zone set, so cached time-in-zone can be reused."""
        return f"{self.source}:{','.join(map(str, self.floors))}"

    def zone_of(self, hr: float) -> int:
        return sum(1 for f in self.floors if hr >= f)

    def describe(self) -> str:
        parts = [f"Z{i + 1}≥{f}" for i, f in enumerate(self.floors)]
        extra = ", ".join(f"{k} {v}" for k, v in (("LTHR", self.lthr), ("max", self.max_hr),
                                                   ("rest", self.resting_hr)) if v)
        return f"{' '.join(parts)} ({self.source}{', ' + extra if extra else ''})"


def _check_floors(values: Any, what: str) -> tuple[int, int, int, int, int]:
    if (not isinstance(values, (list, tuple)) or len(values) != 5
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values)):
        raise ConfigError(f"{what} must be a list of 5 numbers (bpm)")
    floors = tuple(int(round(v)) for v in values)
    if any(b <= a for a, b in zip(floors, floors[1:])) or not 40 <= floors[0] < floors[-1] <= 240:
        raise ConfigError(f"{what} must be increasing bpm values between 40 and 240, got {list(floors)}")
    return floors  # type: ignore[return-value]


def config_zones(athlete: dict[str, Any]) -> Zones | None:
    if "hr_zone_floors" in athlete:
        return Zones(_check_floors(athlete["hr_zone_floors"], "[athlete] hr_zone_floors"), "config:floors",
                     lthr=athlete.get("lthr"))
    if "lthr" in athlete:
        lthr = athlete["lthr"]
        if not isinstance(lthr, (int, float)) or isinstance(lthr, bool) or not 100 <= lthr <= 220:
            raise ConfigError(f"[athlete] lthr must be a heart rate between 100 and 220, got {lthr!r}")
        floors = _check_floors([lthr * p for p in FRIEL_LTHR_PCT], "zones from [athlete] lthr")
        return Zones(floors, "config:lthr", lthr=int(lthr))
    return None


def parse_garmin_zones(payload: Any) -> dict[str, Any]:
    """Pick the running (else default) entry from Garmin's heartRateZones/v2 list."""
    entries = [e for e in (payload if isinstance(payload, list) else [payload]) if isinstance(e, dict)]
    by_sport = {str(e.get("sport", "")).upper(): e for e in entries}
    entry = by_sport.get("RUNNING") or by_sport.get("DEFAULT") or (entries[0] if entries else None)
    if entry is None:
        raise ValueError("Garmin returned no heart-rate zones")
    floors = _check_floors([entry.get(f"zone{i}Floor") for i in range(1, 6)], "Garmin heart-rate zones")
    return {
        "sport": entry.get("sport"),
        "method": entry.get("trainingMethod"),
        "resting_hr": entry.get("restingHeartRateUsed"),
        "lthr": entry.get("lactateThresholdHeartRateUsed"),
        "max_hr": entry.get("maxHeartRateUsed"),
        "floors": list(floors),
        "raw_json": db.dumps(entry),
    }


def save_garmin_zones(conn: sqlite3.Connection, parsed: dict[str, Any]) -> bool:
    """Store the zones if they differ from the latest stored set. Returns True if stored."""
    latest = conn.execute("SELECT * FROM hr_zones ORDER BY fetched_at DESC, id DESC LIMIT 1").fetchone()
    floors = db.dumps(parsed["floors"])
    if latest is not None and latest["floors"] == floors and latest["lthr"] == parsed["lthr"] \
            and latest["max_hr"] == parsed["max_hr"] and latest["resting_hr"] == parsed["resting_hr"]:
        return False
    with conn:
        conn.execute(
            "INSERT INTO hr_zones (fetched_at, source, sport, method, resting_hr, lthr, max_hr, floors, raw_json) "
            "VALUES (?, 'garmin', ?, ?, ?, ?, ?, ?, ?)",
            (db.now_iso(), parsed["sport"], parsed["method"], parsed["resting_hr"], parsed["lthr"],
             parsed["max_hr"], floors, parsed["raw_json"]))
    return True


class ZoneResolver:
    """Which zones apply to a run (by its UTC start, ISO string)."""

    def __init__(self, conn: sqlite3.Connection, athlete: dict[str, Any]):
        self.override = config_zones(athlete)
        self.history = [
            (r["fetched_at"], Zones(tuple(json.loads(r["floors"])), "garmin", lthr=r["lthr"],
                                    max_hr=r["max_hr"], resting_hr=r["resting_hr"], method=r["method"]))
            for r in conn.execute("SELECT * FROM hr_zones ORDER BY fetched_at, id")
        ]

    def for_run(self, start_utc: str | None) -> Zones | None:
        if self.override is not None:
            return self.override
        if not self.history:
            return None
        current = self.history[0][1]
        for fetched_at, zones in self.history:
            if start_utc is not None and fetched_at <= start_utc:
                current = zones
        return current

    def latest(self) -> Zones | None:
        return self.override or (self.history[-1][1] if self.history else None)

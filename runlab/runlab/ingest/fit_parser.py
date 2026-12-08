"""Parse a Garmin FIT file into tidy tables.

Output of :func:`parse_fit`:
  * ``summary``  - one dict of canonical session fields (UTC times, SI units)
  * ``records``  - per-sample stream (usually 1 Hz), one row per timestamp
  * ``laps``     - one row per lap
  * ``events``   - timer start/stop and other events (needed later to find pauses)

Bump PARSER_VERSION whenever the output changes; ``runlab reparse`` then
rebuilds every stored activity from the archived FIT files.
"""
from __future__ import annotations

import io
import math
import warnings
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import fitdecode
import pandas as pd

PARSER_VERSION = 1

_SEMICIRCLE_TO_DEG = 180.0 / 2**31
_FIT_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc)

# canonical column -> FIT field names, in order of preference
RECORD_FIELDS: dict[str, tuple[str, ...]] = {
    "distance_m": ("distance",),
    "speed_mps": ("enhanced_speed", "speed"),
    "heart_rate": ("heart_rate",),
    "cadence": ("cadence",),  # running: strides/min per foot; x2 for steps/min (done in metrics)
    "altitude_m": ("enhanced_altitude", "altitude"),
    "lat": ("position_lat",),
    "lon": ("position_long",),
    "power_w": ("power",),
    "temperature_c": ("temperature",),  # watch sensor: biased by body heat
    "vertical_oscillation_mm": ("vertical_oscillation",),
    "stance_time_ms": ("stance_time",),
    "step_length_mm": ("step_length",),
}
RECORD_COLUMNS = ["timestamp", "elapsed_s", *RECORD_FIELDS]

SESSION_FIELDS: dict[str, tuple[str, ...]] = {
    "sport": ("sport",),
    "sub_sport": ("sub_sport",),
    "start_time": ("start_time",),
    "elapsed_s": ("total_elapsed_time",),
    "timer_s": ("total_timer_time",),
    "distance_m": ("total_distance",),
    "avg_speed_mps": ("enhanced_avg_speed", "avg_speed"),
    "max_speed_mps": ("enhanced_max_speed", "max_speed"),
    "avg_hr": ("avg_heart_rate",),
    "max_hr": ("max_heart_rate",),
    "avg_cadence": ("avg_running_cadence", "avg_cadence"),
    "ascent_m": ("total_ascent",),
    "descent_m": ("total_descent",),
    "calories": ("total_calories",),
    "training_effect": ("total_training_effect",),
    "anaerobic_training_effect": ("total_anaerobic_training_effect",),
}

LAP_FIELDS: dict[str, tuple[str, ...]] = {
    "start_time": ("start_time",),
    "elapsed_s": ("total_elapsed_time",),
    "timer_s": ("total_timer_time",),
    "distance_m": ("total_distance",),
    "avg_speed_mps": ("enhanced_avg_speed", "avg_speed"),
    "avg_hr": ("avg_heart_rate",),
    "max_hr": ("max_heart_rate",),
    "avg_cadence": ("avg_running_cadence", "avg_cadence"),
    "ascent_m": ("total_ascent",),
    "trigger": ("lap_trigger",),
}
LAP_COLUMNS = ["lap_index", *LAP_FIELDS]
EVENT_COLUMNS = ["timestamp", "event", "event_type"]


class FitParseFailure(Exception):
    """The bytes could not be turned into a usable activity."""


@dataclass
class ParsedActivity:
    summary: dict[str, Any]
    records: pd.DataFrame
    laps: pd.DataFrame
    events: pd.DataFrame
    warnings: list[str] = field(default_factory=list)


# ----------------------------------------------------------------- helpers

def unwrap_fit(data: bytes) -> bytes:
    """Return raw FIT bytes. Garmin 'original' downloads are often a ZIP around the .fit."""
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                members = [i for i in zf.infolist() if i.filename.lower().endswith(".fit")]
                if not members:
                    raise FitParseFailure("ZIP archive contains no .fit file")
                biggest = max(members, key=lambda i: i.file_size)
                data = zf.read(biggest)
        except zipfile.BadZipFile as exc:
            raise FitParseFailure(f"corrupt ZIP archive: {exc}") from exc
    if len(data) < 12 or data[8:12] != b".FIT":
        raise FitParseFailure("not a FIT file (missing .FIT signature)")
    return data


def _first(frame: fitdecode.FitDataMessage, names: tuple[str, ...]) -> Any:
    for name in names:
        if frame.has_field(name):
            value = frame.get_value(name, fallback=None)
            if value is not None:
                return value
    return None


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and value > 0:
        return _FIT_EPOCH + timedelta(seconds=value)
    return None


def _as_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _local_offset_s(activity: dict[str, Any]) -> int | None:
    """Offset of the device's local clock from UTC, rounded to 15 min."""
    ts = _as_utc(activity.get("timestamp"))
    local = activity.get("local_timestamp")
    if ts is None or local is None:
        return None
    if isinstance(local, datetime):
        local_naive = local.replace(tzinfo=None)
    elif isinstance(local, (int, float)):
        local_naive = (_FIT_EPOCH + timedelta(seconds=local)).replace(tzinfo=None)
    else:
        return None
    seconds = (local_naive - ts.replace(tzinfo=None)).total_seconds()
    return int(round(seconds / 900.0) * 900)


def _semicircles_to_deg(series: pd.Series) -> pd.Series:
    if series.notna().any() and series.abs().max() > 180:
        return series * _SEMICIRCLE_TO_DEG
    return series


# ----------------------------------------------------------------- parsing

def parse_fit(data: bytes) -> ParsedActivity:
    raw = unwrap_fit(data)
    records: list[dict[str, Any]] = []
    laps: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    sessions: list[dict[str, Any]] = []
    file_id: dict[str, Any] = {}
    activity: dict[str, Any] = {}
    notes: list[str] = []

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            with fitdecode.FitReader(
                io.BytesIO(raw),
                check_crc=fitdecode.CrcCheck.WARN,
                error_handling=fitdecode.ErrorHandling.WARN,
            ) as fit:
                for frame in fit:
                    if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                        continue
                    name = frame.name
                    if name == "record":
                        ts = _as_utc(_first(frame, ("timestamp",)))
                        if ts is None:
                            continue
                        row = {"timestamp": ts}
                        for col, names in RECORD_FIELDS.items():
                            row[col] = _first(frame, names)
                        frac = _first(frame, ("fractional_cadence",))
                        if row["cadence"] is not None and frac is not None:
                            row["cadence"] = row["cadence"] + frac
                        records.append(row)
                    elif name == "lap":
                        lap = {c: _first(frame, n) for c, n in LAP_FIELDS.items()}
                        lap["lap_index"] = len(laps)
                        laps.append(lap)
                    elif name == "event":
                        events.append({
                            "timestamp": _as_utc(_first(frame, ("timestamp",))),
                            "event": _as_str(_first(frame, ("event",))),
                            "event_type": _as_str(_first(frame, ("event_type",))),
                        })
                    elif name == "session":
                        sessions.append({c: _first(frame, n) for c, n in SESSION_FIELDS.items()})
                    elif name == "file_id" and not file_id:
                        file_id = {k: _first(frame, (k,)) for k in
                                   ("type", "manufacturer", "product", "garmin_product", "serial_number")}
                    elif name == "activity":
                        activity = {k: _first(frame, (k,)) for k in ("timestamp", "local_timestamp")}
        except fitdecode.FitError as exc:
            if not records:
                raise FitParseFailure(f"unreadable FIT data: {exc}") from exc
            notes.append(f"file truncated or damaged, kept {len(records)} records: {exc}")
        notes.extend(str(w.message) for w in caught)

    if file_id.get("type") not in (None, "activity", 4):
        raise FitParseFailure(f"FIT file type is {file_id.get('type')!r}, not an activity")
    if not records and not sessions:
        raise FitParseFailure("FIT file has no records and no session")

    rec = _records_frame(records)
    session = sessions[0] if sessions else {}
    if len(sessions) > 1:
        notes.append(f"multisport file with {len(sessions)} sessions; summary uses the first")
    if not sessions:
        notes.append("no session message; summary derived from records")

    start = _as_utc(session.get("start_time")) or (rec["timestamp"].iloc[0] if len(rec) else None)
    if len(rec) and start is not None:
        rec["elapsed_s"] = (rec["timestamp"] - start).dt.total_seconds()

    summary = _summary(session, rec, start, file_id, activity, len(sessions))
    return ParsedActivity(
        summary=summary,
        records=rec,
        laps=_laps_frame(laps),
        events=pd.DataFrame(events, columns=EVENT_COLUMNS),
        warnings=list(dict.fromkeys(notes)),  # de-duplicate, keep order
    )


def _records_frame(records: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(records, columns=[c for c in RECORD_COLUMNS if c != "elapsed_s"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df = (df.sort_values("timestamp", kind="stable")
            .drop_duplicates("timestamp", keep="last")
            .reset_index(drop=True))
    for col in RECORD_FIELDS:
        df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
    df["lat"] = _semicircles_to_deg(df["lat"])
    df["lon"] = _semicircles_to_deg(df["lon"])
    df.insert(1, "elapsed_s", float("nan"))
    return df[RECORD_COLUMNS]


def _laps_frame(laps: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(laps, columns=LAP_COLUMNS)
    df["start_time"] = pd.to_datetime(df["start_time"].map(_as_utc), utc=True)
    df["trigger"] = df["trigger"].map(_as_str)
    return df


def _num(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def _summary(session, rec, start, file_id, activity, n_sessions) -> dict[str, Any]:
    s: dict[str, Any] = {
        "sport": _as_str(session.get("sport")) or "unknown",
        "sub_sport": _as_str(session.get("sub_sport")),
        "start_time": start,
    }
    for key in ("elapsed_s", "timer_s", "distance_m", "avg_speed_mps", "max_speed_mps",
                "avg_hr", "max_hr", "avg_cadence", "ascent_m", "descent_m", "calories",
                "training_effect", "anaerobic_training_effect"):
        s[key] = _num(session.get(key))

    # fill gaps from the stream when the session message is missing or partial
    if len(rec):
        span = (rec["timestamp"].iloc[-1] - rec["timestamp"].iloc[0]).total_seconds()
        s["elapsed_s"] = s["elapsed_s"] if s["elapsed_s"] is not None else span
        if s["distance_m"] is None and rec["distance_m"].notna().any():
            s["distance_m"] = float(rec["distance_m"].max())
        if s["avg_hr"] is None and rec["heart_rate"].notna().any():
            s["avg_hr"] = float(rec["heart_rate"].mean())
        if s["max_hr"] is None and rec["heart_rate"].notna().any():
            s["max_hr"] = float(rec["heart_rate"].max())

    offset = _local_offset_s(activity)
    s["local_offset_s"] = offset
    s["start_time_local"] = (start + timedelta(seconds=offset)).replace(tzinfo=None) \
        if (start is not None and offset is not None) else None
    s["n_records"] = int(len(rec))
    s["n_sessions"] = int(n_sessions)
    s["has_hr"] = bool(rec["heart_rate"].notna().any()) if len(rec) else False
    s["has_gps"] = bool(rec["lat"].notna().any()) if len(rec) else False
    s["has_power"] = bool(rec["power_w"].notna().any()) if len(rec) else False
    maker = file_id.get("manufacturer")
    product = file_id.get("garmin_product") or file_id.get("product")
    s["device"] = " ".join(str(x) for x in (maker, product) if x is not None) or None
    return s

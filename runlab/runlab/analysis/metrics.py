"""Per-run aerobic metrics from a parsed stream.

Definitions
  * Analysis window: moving samples after the warm-up and before the cool-down.
    Moving time ignores pauses (gaps between samples longer than ``MAX_GAP_S``)
    and samples slower than ``min_speed_mps`` (standing, walking breaks).
  * EF (speed)  = mean speed in m/min / mean HR       (higher = fitter)
  * EF (power)  = mean power in W / mean HR
  * Decoupling  = (output:HR in first half - output:HR in second half)
                  / output:HR in first half * 100, split by moving time.
                  Positive = HR drifted up for the same output. < 5 % is the usual
                  "aerobically solid" mark for a steady run.
  * Flags say when a number should not be compared with others:
      treadmill    speed is from the wrist sensor, not GPS
      too_short    window too short for EF (< min_ef_s) or decoupling (< min_decoupling_s)
      unsteady     pace (or power) varies too much, e.g. intervals or a fartlek
      hilly        more than ``hilly_m_per_km`` of climbing in the window
      hr_gaps      more than 10 % of the window has no valid heart rate
      no_power     no running power recorded

Bump METRICS_VERSION whenever a definition or default changes; ``runlab
analyze`` then recomputes every run.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..config import ConfigError

METRICS_VERSION = 1
MAX_GAP_S = 5.0                 # larger gaps between samples are pauses


@dataclass(frozen=True)
class AnalysisSettings:
    warmup_s: float = 600.0          # skip the first 10 min of moving time (HR still rising)
    cooldown_s: float = 60.0         # skip the last minute
    min_speed_mps: float = 1.0       # slower than this is standing or walking
    min_ef_s: float = 600.0          # need >= 10 min in the window for EF
    min_decoupling_s: float = 1200.0 # need >= 20 min in the window for decoupling
    unsteady_cv: float = 0.12        # coefficient of variation of 30 s-smoothed output
    hilly_m_per_km: float = 10.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AnalysisSettings":
        try:
            known = {k: float(v) for k, v in raw.items() if k in cls.__dataclass_fields__}
        except (TypeError, ValueError):
            raise ConfigError("[analysis] settings must be numbers") from None
        unknown = set(raw) - set(known)
        if unknown:
            raise ConfigError(f"[analysis] unknown settings: {sorted(unknown)}")
        if any(v < 0 for v in known.values()):
            raise ConfigError("[analysis] settings must be >= 0")
        return cls(**known)


def _mean(s: pd.Series) -> float | None:
    s = s.dropna()
    return float(s.mean()) if len(s) else None


def _ratio(out: pd.Series, hr: pd.Series) -> float | None:
    both = pd.concat([out, hr], axis=1).dropna()
    if len(both) < 60:
        return None
    o, h = both.iloc[:, 0].mean(), both.iloc[:, 1].mean()
    return float(o / h) if h > 0 else None


def _cv(s: pd.Series) -> float | None:
    smooth = s.rolling(30, min_periods=15).mean().dropna()
    if len(smooth) < 60 or smooth.mean() <= 0:
        return None
    return float(smooth.std() / smooth.mean())


def _decoupling(first: float | None, second: float | None) -> float | None:
    if first is None or second is None or first <= 0:
        return None
    return round((first - second) / first * 100.0, 2)


def _r(value: float | None, digits: int) -> float | None:
    return None if value is None or not np.isfinite(value) else round(float(value), digits)


def prepare(stream: pd.DataFrame, settings: AnalysisSettings = AnalysisSettings()) -> pd.DataFrame:
    """Per-sample frame shared by all analyses.

    Columns: dt (seconds this sample counts for; 0 across pauses), moving,
    t (cumulative moving time), in_window, and cleaned speed / hr / power
    (NaN when out of range), cadence, alt.
    """
    df = stream.sort_values("timestamp").reset_index(drop=True)
    dt = df["timestamp"].diff().dt.total_seconds().fillna(0.0)
    dt = dt.where(dt <= MAX_GAP_S, 0.0)                        # pauses add no moving time
    speed = df["speed_mps"].where(df["speed_mps"].between(0, 8))
    moving = speed >= settings.min_speed_mps
    t_moving = (dt * moving).cumsum()
    moving_s = float(t_moving.iloc[-1]) if len(df) else 0.0
    in_window = moving & (t_moving >= settings.warmup_s) & (t_moving <= moving_s - settings.cooldown_s)
    return pd.DataFrame({
        "dt": dt, "moving": moving, "t": t_moving, "in_window": in_window, "speed": speed,
        "hr": df["heart_rate"].where(df["heart_rate"].between(50, 230)),
        "power": df["power_w"].where(df["power_w"].between(30, 1000)),
        "cadence": df["cadence"], "alt": df["altitude_m"],
    })


def analyze_run(stream: pd.DataFrame, *, treadmill: bool = False,
                settings: AnalysisSettings = AnalysisSettings()) -> dict[str, Any]:
    """Metrics for one run. ``stream`` has the columns written by the parser."""
    p = prepare(stream, settings)
    flags: list[str] = ["treadmill"] if treadmill else []
    dt, speed, hr, power = p["dt"], p["speed"], p["hr"], p["power"]
    t_moving, in_window = p["t"], p["in_window"]
    moving_s = float(t_moving.iloc[-1]) if len(p) else 0.0
    df = p.rename(columns={"alt": "altitude_m"})
    w = pd.DataFrame({"t": t_moving, "speed": speed, "hr": hr, "power": power,
                      "cadence": df["cadence"], "alt": df["altitude_m"]})[in_window]
    window_s = float(dt[in_window].sum())

    has_power = bool(power[in_window].notna().sum() >= 60)
    if not has_power:
        flags.append("no_power")
    hr_gap_share = float(w["hr"].isna().mean()) if len(w) else 1.0
    if hr_gap_share > 0.10:
        flags.append("hr_gaps")

    ascent = None
    if not treadmill and w["alt"].notna().sum() >= 60:
        alt = w["alt"].rolling(30, min_periods=10, center=True).mean()
        ascent = float(alt.diff().clip(lower=0).sum())
    dist_window = float((w["speed"] * dt[in_window]).sum()) if len(w) else 0.0
    if ascent is not None and dist_window > 0 and ascent / (dist_window / 1000) > settings.hilly_m_per_km:
        flags.append("hilly")

    speed_cv = _cv(w["speed"]) if len(w) else None
    power_cv = _cv(w["power"]) if has_power else None
    steadiness = power_cv if power_cv is not None else speed_cv
    if steadiness is not None and steadiness > settings.unsteady_cv:
        flags.append("unsteady")

    ef_ok = window_s >= settings.min_ef_s
    dec_ok = window_s >= settings.min_decoupling_s
    if not dec_ok:
        flags.append("too_short")

    ef_speed = _ratio(w["speed"] * 60.0, w["hr"]) if ef_ok else None
    ef_power = _ratio(w["power"], w["hr"]) if ef_ok and has_power else None

    dec_speed = dec_power = hr_drift = None
    if dec_ok:
        mid = w["t"].iloc[0] + (w["t"].iloc[-1] - w["t"].iloc[0]) / 2
        a, b = w[w["t"] <= mid], w[w["t"] > mid]
        dec_speed = _decoupling(_ratio(a["speed"], a["hr"]), _ratio(b["speed"], b["hr"]))
        if has_power:
            dec_power = _decoupling(_ratio(a["power"], a["hr"]), _ratio(b["power"], b["hr"]))
        h1, h2 = _mean(a["hr"]), _mean(b["hr"])
        hr_drift = None if h1 is None or h2 is None else h2 - h1

    cad = _mean(w["cadence"])
    return {
        "metrics_version": METRICS_VERSION,
        "is_treadmill": int(treadmill),
        "moving_s": _r(moving_s, 1),
        "window_s": _r(window_s, 1),
        "window_distance_m": _r(dist_window, 1),
        "avg_speed_mps": _r(_mean(w["speed"]), 3),
        "avg_hr": _r(_mean(w["hr"]), 1),
        "avg_power_w": _r(_mean(w["power"]), 1) if has_power else None,
        "avg_cadence_spm": _r(cad * 2, 1) if cad is not None else None,
        "window_ascent_m": _r(ascent, 1),
        "ef_speed": _r(ef_speed, 4),
        "ef_power": _r(ef_power, 4),
        "decoupling_speed_pct": dec_speed,
        "decoupling_power_pct": dec_power,
        "hr_drift_bpm": _r(hr_drift, 1),
        "speed_cv": _r(speed_cv, 4),
        "power_cv": _r(power_cv, 4),
        "hr_gap_share": _r(hr_gap_share, 3),
        "flags": flags,
    }


def start_position(stream: pd.DataFrame) -> tuple[float, float] | None:
    """Median of the first minute of valid GPS fixes."""
    pos = stream[["lat", "lon"]].dropna()
    pos = pos[pos["lat"].between(-90, 90) & pos["lon"].between(-180, 180)
              & ~((pos["lat"] == 0) & (pos["lon"] == 0))]
    if pos.empty:
        return None
    head = pos.head(60)
    return float(head["lat"].median()), float(head["lon"].median())

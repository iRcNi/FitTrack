"""Phase 3: what kind of run was it, and did it do its job?

Run type
  * A tag in the run name always wins: #recovery, #easy, #long, #tempo,
    #threshold, #intervals, #race (aliases in TAGS).
  * Otherwise it is classified automatically, in this order:
      intervals  pace/power is unsteady and >= 8 % of the time is in zone 4+
      long       moving time >= long_run_min_s and average HR at most zone 3
      by the zone of the average heart rate in the analysis window:
        zone 0-1 -> recovery (if <= recovery_max_s, else easy), 2 -> easy,
        3 -> tempo, 4+ -> threshold
    Races are never guessed: tag them.

Verdict: each type has a purpose, checked against time in zones and decoupling.
  good = on target, ok = partly, off = missed the purpose, n/a = nothing to check.
  EF is compared with the median of similar earlier runs (same type group,
  indoor vs outdoor kept apart) as information; it does not change the verdict.

Bump ASSESS_VERSION when a rule changes.
"""
from __future__ import annotations

import json
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from ..config import ConfigError
from .metrics import AnalysisSettings, prepare
from .zones import Zones

ASSESS_VERSION = 1
RUN_TYPES = ("recovery", "easy", "long", "tempo", "threshold", "intervals", "race", "unknown")
TAGS = {
    "recovery": "recovery", "rec": "recovery",
    "easy": "easy", "base": "easy", "z2": "easy", "aerobic": "easy",
    "long": "long", "lsd": "long", "longrun": "long",
    "tempo": "tempo",
    "threshold": "threshold", "lt": "threshold", "cruise": "threshold",
    "intervals": "intervals", "interval": "intervals", "int": "intervals", "vo2": "intervals",
    "reps": "intervals", "hills": "intervals", "fartlek": "intervals",
    "race": "race",
}
AEROBIC = {"recovery", "easy", "long"}
RANK = {"good": 0, "ok": 1, "off": 2}
VERDICT_WORDS = {"good": "on target", "ok": "partly on target", "off": "missed its purpose",
                 "n/a": "no verdict"}


@dataclass(frozen=True)
class AssessSettings:
    long_run_min_s: float = 4500.0      # 75 min
    recovery_max_s: float = 2700.0      # 45 min
    baseline_days: float = 60.0
    baseline_min_runs: float = 3.0
    ef_change_pct: float = 3.0
    heat_dew_diff_c: float = 5.0        # note when dew point differs this much from the baseline runs

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AssessSettings":
        unknown = set(raw) - set(cls.__dataclass_fields__)
        if unknown:
            raise ConfigError(f"[assess] unknown settings: {sorted(unknown)}")
        try:
            values = {k: float(v) for k, v in raw.items()}
        except (TypeError, ValueError):
            raise ConfigError("[assess] settings must be numbers") from None
        if any(v < 0 for v in values.values()):
            raise ConfigError("[assess] settings must be >= 0")
        return cls(**values)


# ------------------------------------------------------------------ inputs

def tag_type(name: str | None) -> str | None:
    for tag in re.findall(r"#([A-Za-z0-9_]+)", name or ""):
        if tag.lower() in TAGS:
            return TAGS[tag.lower()]
    return None


def time_in_zones(stream: pd.DataFrame, zones: Zones,
                  settings: AnalysisSettings = AnalysisSettings()) -> dict[str, Any]:
    """Share of time in zones 0..5, over the analysis window, or over all moving
    time when the window is shorter than ``min_ef_s`` (short runs)."""
    p = prepare(stream, settings)
    window = p[p["in_window"]]
    basis = "window"
    if window["dt"].sum() < settings.min_ef_s:
        window, basis = p[p["moving"]], "moving"
    window = window[window["hr"].notna()]
    total = float(window["dt"].sum())
    shares = [0.0] * 6
    if total > 0:
        zone = window["hr"].map(zones.zone_of)
        for z, secs in window.groupby(zone)["dt"].sum().items():
            shares[int(z)] = round(float(secs) / total, 4)
    avg_hr = float((window["hr"] * window["dt"]).sum() / total) if total > 0 else None
    return {"shares": shares, "basis": basis, "seconds": round(total, 1),
            "avg_hr": round(avg_hr, 1) if avg_hr is not None else None}


# ---------------------------------------------------------- classification

def classify(name: str | None, metrics: dict[str, Any], tiz: dict[str, Any] | None,
             zones: Zones | None, s: AssessSettings) -> tuple[str, str, str]:
    """(run_type, source, reason)."""
    tagged = tag_type(name)
    if tagged:
        return tagged, "tag", f"tagged in the name ({name})"
    if zones is None or not tiz or tiz["avg_hr"] is None:
        return "unknown", "auto", "no heart-rate zones or no heart rate"
    shares = tiz["shares"]
    hard = shares[4] + shares[5]
    flags = metrics.get("flags") or []
    moving = metrics.get("moving_s") or 0.0
    avg_zone = zones.zone_of(tiz["avg_hr"])
    if "unsteady" in flags and hard >= 0.08:
        return "intervals", "auto", f"pace/power varies a lot and {hard:.0%} of the time is in zone 4+"
    if moving >= s.long_run_min_s and avg_zone <= 3:
        return "long", "auto", f"{moving / 60:.0f} min moving (long run from {s.long_run_min_s / 60:.0f} min)"
    why = f"average HR {tiz['avg_hr']:.0f} is zone {avg_zone}"
    if avg_zone <= 1:
        return ("recovery", "auto", why) if moving <= s.recovery_max_s else ("easy", "auto", why)
    if avg_zone == 2:
        return "easy", "auto", why
    if avg_zone == 3:
        return "tempo", "auto", why
    return "threshold", "auto", why


# ----------------------------------------------------------------- verdict

def _band(value: float, good: float, ok: float, higher_is_better: bool) -> str:
    if higher_is_better:
        return "good" if value >= good else "ok" if value >= ok else "off"
    return "good" if value <= good else "ok" if value <= ok else "off"


def purpose_checks(run_type: str, metrics: dict[str, Any], tiz: dict[str, Any] | None,
                   zones: Zones | None) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, message: str) -> None:
        checks.append({"name": name, "status": status, "message": message})

    if tiz is None or zones is None or tiz["avg_hr"] is None:
        return checks
    z = tiz["shares"]
    f = zones.floors
    if run_type == "easy":
        above = sum(z[3:])
        add("intensity", _band(above, 0.10, 0.25, False),
            f"{above:.0%} of the run above zone 2 (≥ {f[2]} bpm); easy runs should stay under ~10 %")
    elif run_type == "recovery":
        above = sum(z[3:])
        add("intensity", _band(above, 0.05, 0.15, False),
            f"{above:.0%} of the run above zone 2 (≥ {f[2]} bpm); recovery should stay in zones 1-2")
    elif run_type == "long":
        above = sum(z[3:])
        add("intensity", _band(above, 0.20, 0.40, False),
            f"{above:.0%} of the run above zone 2 (≥ {f[2]} bpm)")
        dec = metrics.get("decoupling_power_pct")
        kind = "power"
        if dec is None:
            dec, kind = metrics.get("decoupling_speed_pct"), "pace"
        if dec is not None:
            add("durability", _band(dec, 5.0, 8.0, False),
                f"decoupling {dec:.1f} % ({kind}:HR); under 5 % means the aerobic base held up")
    elif run_type == "tempo":
        share = z[3] + z[4]
        add("intensity", _band(share, 0.60, 0.40, True),
            f"{share:.0%} of the run in zones 3-4 ({f[2]}-{f[4] - 1} bpm); tempo aims for most of it")
        if z[5] > 0.10:
            add("control", "ok", f"{z[5]:.0%} in zone 5: harder than tempo")
    elif run_type == "threshold":
        share = z[4] + z[5]
        add("intensity", _band(share, 0.50, 0.30, True),
            f"{share:.0%} of the run in zone 4+ (≥ {f[3]} bpm)")
    elif run_type == "intervals":
        share = z[4] + z[5]
        add("intensity", _band(share, 0.10, 0.05, True),
            f"{share:.0%} of the run in zone 4+ (≥ {f[3]} bpm); the hard reps should get there")
    if "hr_gaps" in (metrics.get("flags") or []):
        add("data", "ok", "heart rate missing for part of the run; treat the zones with care")
    return checks


def overall(checks: list[dict[str, str]]) -> str:
    ranked = [c["status"] for c in checks if c["status"] in RANK]
    return max(ranked, key=RANK.__getitem__) if ranked else "n/a"


@dataclass
class RunInput:
    activity_id: str
    start_utc: str
    name: str | None
    indoor: bool
    metrics: dict[str, Any]
    dew_point_c: float | None
    run_type: str = "unknown"


def baseline(run: RunInput, history: list[RunInput], s: AssessSettings) -> dict[str, Any] | None:
    """EF of ``run`` against the median of similar earlier runs."""
    use_power = run.metrics.get("ef_power") is not None
    key = "ef_power" if use_power else "ef_speed"
    value = run.metrics.get(key)
    if value is None:
        return None
    start = datetime.fromisoformat(run.start_utc)
    group = AEROBIC if run.run_type in AEROBIC else {run.run_type}
    peers = [h for h in history
             if h.run_type in group and h.indoor == run.indoor and h.metrics.get(key) is not None
             and start - timedelta(days=s.baseline_days) <= datetime.fromisoformat(h.start_utc) < start]
    if len(peers) < s.baseline_min_runs:
        return None
    base = statistics.median(h.metrics[key] for h in peers)
    delta = (value - base) / base * 100
    status = "better" if delta >= s.ef_change_pct else "worse" if delta <= -s.ef_change_pct else "same"
    label = "EF (power)" if use_power else "EF (pace)"
    msg = {"better": "better than", "worse": "below", "same": "in line with"}[status]
    message = f"{label} {value:.3f} is {delta:+.1f} % vs the median of {len(peers)} similar runs ({msg} usual)"
    dews = [h.dew_point_c for h in peers if h.dew_point_c is not None]
    if run.dew_point_c is not None and dews:
        diff = run.dew_point_c - statistics.median(dews)
        if abs(diff) >= s.heat_dew_diff_c:
            message += (f"; dew point {run.dew_point_c:.0f} °C vs usual {statistics.median(dews):.0f} °C, "
                        f"so {'heat/humidity likely cost' if diff > 0 else 'cooler air likely helped'} some EF")
    return {"baseline_ef": round(base, 4), "baseline_n": len(peers), "ef_delta_pct": round(delta, 2),
            "check": {"name": "efficiency", "status": "info", "message": message}}


def assess(run: RunInput, tiz: dict[str, Any] | None, zones: Zones | None,
           history: list[RunInput], s: AssessSettings) -> dict[str, Any]:
    """Full assessment row for one run. ``history`` holds earlier runs (already typed)."""
    run_type, source, reason = classify(run.name, run.metrics, tiz, zones, s)
    run.run_type = run_type
    checks = purpose_checks(run_type, run.metrics, tiz, zones)
    verdict = overall(checks)
    if run_type == "race":
        verdict = "n/a"
    base = baseline(run, history, s)
    if base:
        checks.append(base["check"])
    worst = next((c["message"] for c in checks if c["status"] == verdict), None)
    summary = f"{run_type} run {VERDICT_WORDS[verdict]}"
    if worst and verdict in ("ok", "off"):
        summary += f": {worst}"
    if tiz and tiz["basis"] == "moving":
        reason += " (short run: zones over the whole run)"
    return {
        "assess_version": ASSESS_VERSION,
        "run_type": run_type,
        "type_source": source,
        "type_reason": reason,
        "zones_key": zones.key if zones else None,
        "time_in_zones": json.dumps(tiz) if tiz else None,
        "verdict": verdict,
        "summary": summary,
        "checks": json.dumps(checks, ensure_ascii=False),
        "baseline_ef": base["baseline_ef"] if base else None,
        "baseline_n": base["baseline_n"] if base else None,
        "ef_delta_pct": base["ef_delta_pct"] if base else None,
    }

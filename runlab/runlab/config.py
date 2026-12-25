"""Load and validate config.toml."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SOURCES = ("garmin", "folder")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SyncConfig:
    source: str = "folder"
    folder: Path | None = None
    initial_backfill_days: int = 3650
    overlap_days: int = 3
    sports: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    path: Path
    data_dir: Path
    sync: SyncConfig
    garmin: dict[str, Any] = field(default_factory=dict)
    athlete: dict[str, Any] = field(default_factory=dict)
    analysis: dict[str, Any] = field(default_factory=dict)
    weather: dict[str, Any] = field(default_factory=dict)
    assess: dict[str, Any] = field(default_factory=dict)
    lyfta: dict[str, Any] = field(default_factory=dict)
    plan: dict[str, Any] = field(default_factory=dict)
    readiness: dict[str, Any] = field(default_factory=dict)
    server: dict[str, Any] = field(default_factory=dict)
    fatsecret: dict[str, Any] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "runlab.sqlite"


def _resolve(root: Path, value: str) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (root / p).resolve()


def _int(section: dict, key: str, default: int, minimum: int = 0) -> int:
    value = section.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigError(f"[sync] {key} must be an integer >= {minimum}, got {value!r}")
    return value


def load_config(path: str | Path) -> Config:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise ConfigError(f"config file not found: {path} (copy config.example.toml to start)")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    root = path.parent

    paths = raw.get("paths", {})
    data_dir = _resolve(root, paths.get("data_dir", "data"))

    s = raw.get("sync", {})
    source = s.get("source", "folder")
    if source not in SOURCES:
        raise ConfigError(f"[sync] source must be one of {SOURCES}, got {source!r}")
    folder = _resolve(root, s["folder"]) if s.get("folder") else None
    sports = s.get("sports", [])
    if not isinstance(sports, list) or not all(isinstance(x, str) for x in sports):
        raise ConfigError("[sync] sports must be a list of strings")
    server = dict(raw.get("server", {}))
    hosts = server.get("allowed_hosts", [])
    if not isinstance(hosts, list) or not all(isinstance(x, str) and x for x in hosts):
        raise ConfigError("[server] allowed_hosts must be a list of host names")

    sync = SyncConfig(
        source=source,
        folder=folder,
        initial_backfill_days=_int(s, "initial_backfill_days", 3650, 1),
        overlap_days=_int(s, "overlap_days", 3, 0),
        sports=tuple(x.lower() for x in sports),
    )
    return Config(
        path=path,
        data_dir=data_dir,
        sync=sync,
        garmin=dict(raw.get("garmin", {})),
        athlete=dict(raw.get("athlete", {})),
        analysis=dict(raw.get("analysis", {})),
        weather=dict(raw.get("weather", {})),
        assess=dict(raw.get("assess", {})),
        lyfta=dict(raw.get("lyfta", {})),
        plan=dict(raw.get("plan", {})),
        readiness=dict(raw.get("readiness", {})),
        server=server,
        fatsecret=dict(raw.get("fatsecret", {})),
    )

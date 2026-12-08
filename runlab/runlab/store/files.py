"""On-disk files: the archived FIT originals and the per-activity Parquet streams.

Layout under data_dir:
    fit/<year>/<activity_id>.fit          original bytes, never modified (source of truth)
    streams/<year>/<activity_id>.parquet  parsed per-second stream (rebuildable)
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime
from pathlib import Path

import pandas as pd

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def check_activity_id(activity_id: str) -> str:
    activity_id = str(activity_id)
    if not _SAFE_ID.match(activity_id) or activity_id in (".", ".."):
        raise ValueError(f"activity id not usable as a file name: {activity_id!r}")
    return activity_id


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class FileStore:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)

    def _rel(self, kind: str, activity_id: str, start: datetime | None, suffix: str) -> str:
        year = f"{start.year:04d}" if start else "unknown"
        return f"{kind}/{year}/{check_activity_id(activity_id)}{suffix}"

    def abs(self, relpath: str) -> Path:
        return self.data_dir / relpath

    def save_fit(self, activity_id: str, start: datetime | None, fit_bytes: bytes) -> str:
        rel = self._rel("fit", activity_id, start, ".fit")
        target = self.abs(rel)
        if not (target.exists() and sha256(target.read_bytes()) == sha256(fit_bytes)):
            _atomic_write(target, fit_bytes)
        return rel

    def read_fit(self, relpath: str) -> bytes:
        return self.abs(relpath).read_bytes()

    def write_stream(self, activity_id: str, start: datetime | None, df: pd.DataFrame) -> str:
        rel = self._rel("streams", activity_id, start, ".parquet")
        target = self.abs(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        df.to_parquet(tmp, index=False, compression="zstd")
        os.replace(tmp, target)
        return rel

    def read_stream(self, relpath: str) -> pd.DataFrame:
        return pd.read_parquet(self.abs(relpath))

    def remove(self, relpath: str | None) -> None:
        if relpath:
            self.abs(relpath).unlink(missing_ok=True)

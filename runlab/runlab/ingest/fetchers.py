"""Where activities come from.

Any object with ``name``, ``list_activities(since)`` and ``download_fit(activity_id)``
works as a fetcher. The sync engine never talks to Garmin directly.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Protocol

NAME_KEYS = ("activityName", "activity_name", "name", "title")


@dataclass
class ActivityRef:
    """One activity the fetcher knows about, before its FIT file is downloaded."""
    activity_id: str
    summary: dict[str, Any] = field(default_factory=dict)  # stored verbatim as JSON
    start_time: datetime | None = None                     # optional, for logging only

    @property
    def name(self) -> str | None:
        for key in NAME_KEYS:
            value = self.summary.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None


class Fetcher(Protocol):
    name: str

    def list_activities(self, since: datetime) -> Iterable[ActivityRef]:
        """Activities that started on or after ``since`` (UTC). Extra older ones are fine."""
        ...

    def download_fit(self, activity_id: str) -> bytes:
        """The original FIT file, or a ZIP containing it."""
        ...


class FolderFetcher:
    """Reads ``*.fit`` / ``*.zip`` files from a folder.

    Activity ID = leading digits of the file name (Garmin's ``123456789_ACTIVITY.fit``
    becomes ``123456789``), otherwise the file stem. An optional ``<stem>.json``
    next to a file is used as its summary, so a fetcher that dumps FIT + summary
    JSON into a folder works with no extra code.
    ``since`` is ignored: already-stored activities are skipped by the sync engine.
    """
    name = "folder"

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._files: dict[str, Path] = {}

    @staticmethod
    def id_for(path: Path) -> str:
        m = re.match(r"^(\d+)", path.stem)
        return m.group(1) if m else re.sub(r"[^A-Za-z0-9_.-]", "_", path.stem)

    def list_activities(self, since: datetime) -> Iterable[ActivityRef]:
        if not self.folder.is_dir():
            raise FileNotFoundError(f"folder not found: {self.folder}")
        self._files.clear()
        candidates = sorted(p for p in self.folder.iterdir()
                            if p.is_file() and p.suffix.lower() in (".fit", ".zip"))
        for path in candidates:
            activity_id = self.id_for(path)
            if activity_id in self._files:
                continue  # same activity as .fit and .zip: keep the first
            self._files[activity_id] = path
            sidecar = path.with_suffix(".json")
            summary: dict[str, Any] = {}
            if sidecar.is_file():
                try:
                    loaded = json.loads(sidecar.read_text(encoding="utf-8"))
                    summary = loaded if isinstance(loaded, dict) else {"value": loaded}
                except json.JSONDecodeError as exc:
                    summary = {"_sidecar_error": str(exc)}
            yield ActivityRef(activity_id=activity_id, summary=summary)

    def download_fit(self, activity_id: str) -> bytes:
        return self._files[activity_id].read_bytes()

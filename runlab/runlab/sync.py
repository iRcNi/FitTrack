"""Sync engine: fetch -> parse -> archive -> store. Safe to run as often as you like.

Rules
  * Idempotent: keyed by activity_id. A stored activity is skipped unless the
    parser version changed, its FIT file is missing, or ``force`` is set.
  * Only the summary changed (e.g. you renamed the run to add #easy)? The
    metadata is updated without downloading the FIT again.
  * Parser upgraded? Rebuilt from the archived FIT, no download.
  * One bad activity never stops the run; it is logged in ingest_errors and
    retried on the next sync.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Config
from .ingest.fetchers import ActivityRef, Fetcher
from .ingest.fit_parser import PARSER_VERSION, parse_fit, unwrap_fit
from .store import db
from .store.files import FileStore, check_activity_id, sha256

log = logging.getLogger("runlab.sync")


@dataclass
class SyncResult:
    new: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {"new": self.new, "updated": self.updated, "skipped": self.skipped, "failed": self.failed}


def compute_since(conn: sqlite3.Connection, cfg: Config, override: datetime | None = None) -> datetime:
    if override is not None:
        return override if override.tzinfo else override.replace(tzinfo=timezone.utc)
    latest = db.latest_start(conn)
    if latest is not None:
        return latest - timedelta(days=cfg.sync.overlap_days)
    return datetime.now(timezone.utc) - timedelta(days=cfg.sync.initial_backfill_days)


def ingest_activity(
    conn: sqlite3.Connection,
    store: FileStore,
    cfg: Config,
    activity_id: str,
    summary: dict[str, Any],
    data: bytes,
    existing: sqlite3.Row | None = None,
) -> dict[str, Any]:
    """Parse FIT bytes and write files + DB rows for one activity. Returns the stored row."""
    fit_bytes = unwrap_fit(data)
    parsed = parse_fit(fit_bytes)
    s = parsed.summary
    start = s["start_time"]
    filtered = bool(cfg.sync.sports) and s["sport"].lower() not in cfg.sync.sports

    fit_rel = store.save_fit(activity_id, start, fit_bytes)
    stream_rel = None if filtered else store.write_stream(activity_id, start, parsed.records)

    ts = db.now_iso()
    row = {
        "activity_id": activity_id,
        "status": "filtered" if filtered else "ok",
        "name": ActivityRef(activity_id, summary).name,
        "sport": s["sport"],
        "sub_sport": s["sub_sport"],
        "start_time_utc": db.iso(start),
        "local_offset_s": s["local_offset_s"],
        "start_time_local": db.iso(s["start_time_local"]),
        **{k: s[k] for k in ("elapsed_s", "timer_s", "distance_m", "avg_speed_mps", "max_speed_mps",
                             "avg_hr", "max_hr", "avg_cadence", "ascent_m", "descent_m", "calories",
                             "training_effect", "anaerobic_training_effect", "n_records",
                             "n_sessions", "device")},
        "has_hr": int(s["has_hr"]),
        "has_gps": int(s["has_gps"]),
        "has_power": int(s["has_power"]),
        "fit_sha256": sha256(fit_bytes),
        "fit_file": fit_rel,
        "stream_file": stream_rel,
        "parser_version": PARSER_VERSION,
        "parse_warnings": db.dumps(parsed.warnings) if parsed.warnings else None,
        "summary_json": db.dumps(summary),
        "ingested_at": ts,
        "updated_at": ts,
    }
    with conn:
        db.upsert_activity(conn, row)
        db.replace_laps(conn, activity_id, parsed.laps)
        db.replace_events(conn, activity_id, parsed.events)
        db.clear_error(conn, activity_id)

    if existing is not None:  # files can move (e.g. year folder) or a stream can become obsolete
        for old in (existing["fit_file"], existing["stream_file"]):
            if old and old not in (fit_rel, stream_rel):
                store.remove(old)

    for w in parsed.warnings:
        log.warning("%s: %s", activity_id, w)
    return row


def _describe(row: dict[str, Any]) -> str:
    km = f"{row['distance_m'] / 1000:.2f} km" if row.get("distance_m") else "no distance"
    when = (row.get("start_time_local") or row.get("start_time_utc") or "?")[:16]
    tag = " [filtered]" if row["status"] == "filtered" else ""
    return f"{row['activity_id']} {when} {row['sport']} {km}{tag}"


def sync(cfg: Config, fetcher: Fetcher, *, since: datetime | None = None, force: bool = False) -> SyncResult:
    conn = db.connect(cfg.db_path)
    store = FileStore(cfg.data_dir)
    result = SyncResult()
    since = compute_since(conn, cfg, since)
    run_id = db.start_sync_run(conn, fetcher.name, since)
    log.info("sync from %s via %s", since.date(), fetcher.name)
    try:
        for ref in fetcher.list_activities(since):
            activity_id = str(ref.activity_id)
            try:
                check_activity_id(activity_id)
                existing = db.get_activity(conn, activity_id)
                summary_json = db.dumps(ref.summary)
                archived = existing is not None and store.abs(existing["fit_file"]).is_file()

                if existing is not None and archived and not force \
                        and existing["parser_version"] == PARSER_VERSION:
                    if existing["summary_json"] != summary_json:
                        with conn:
                            db.update_metadata(conn, activity_id, ref.name, summary_json)
                        result.updated += 1
                        log.info("metadata %s (%s)", activity_id, ref.name)
                    else:
                        result.skipped += 1
                    continue

                data = store.read_fit(existing["fit_file"]) if (archived and not force) \
                    else fetcher.download_fit(activity_id)
                row = ingest_activity(conn, store, cfg, activity_id, ref.summary, data, existing)
                if existing is None:
                    result.new += 1
                    log.info("new      %s", _describe(row))
                else:
                    result.updated += 1
                    log.info("rebuilt  %s", _describe(row))
            except Exception as exc:  # one bad activity must not stop the sync
                message = f"{type(exc).__name__}: {exc}"
                result.failed += 1
                result.errors.append((activity_id, message))
                db.record_error(conn, activity_id, message)
                log.error("failed   %s: %s", activity_id, message)
    finally:
        db.finish_sync_run(conn, run_id, result.counts())
        conn.close()
    return result


def reparse(cfg: Config, activity_ids: list[str] | None = None) -> SyncResult:
    """Rebuild activities from their archived FIT files (after changing the parser or sports filter)."""
    conn = db.connect(cfg.db_path)
    store = FileStore(cfg.data_dir)
    result = SyncResult()
    try:
        for activity_id in activity_ids or db.all_activity_ids(conn):
            existing = db.get_activity(conn, activity_id)
            if existing is None:
                result.failed += 1
                result.errors.append((activity_id, "not in database"))
                continue
            try:
                summary = json.loads(existing["summary_json"] or "{}")
                data = store.read_fit(existing["fit_file"])
                ingest_activity(conn, store, cfg, activity_id, summary, data, existing)
                result.updated += 1
            except Exception as exc:
                result.failed += 1
                result.errors.append((activity_id, f"{type(exc).__name__}: {exc}"))
    finally:
        conn.close()
    return result

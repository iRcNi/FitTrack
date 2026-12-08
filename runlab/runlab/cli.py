"""Command line: runlab [--config PATH] {sync, reparse, status, show}."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, ConfigError, load_config
from .ingest.fetchers import FolderFetcher
from .store import db
from .store.files import FileStore
from .sync import SyncResult, reparse, sync


def _fetcher(cfg: Config, source: str | None, folder: str | None):
    source = source or cfg.sync.source
    if source == "folder":
        path = Path(folder) if folder else cfg.sync.folder
        if path is None:
            raise ConfigError("no folder given: set [sync] folder or pass --path")
        return FolderFetcher(path)
    from .ingest.garmin import GarminFetcher
    return GarminFetcher(cfg.garmin)


def _report(result: SyncResult) -> int:
    c = result.counts()
    print(f"new {c['new']}  updated {c['updated']}  skipped {c['skipped']}  failed {c['failed']}")
    for activity_id, message in result.errors:
        print(f"  ! {activity_id}: {message}")
    return 1 if result.failed else 0


def _date(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _hms(seconds) -> str:
    if seconds is None:
        return "-"
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def cmd_sync(cfg: Config, args) -> int:
    fetcher = _fetcher(cfg, args.source, args.path)
    return _report(sync(cfg, fetcher, since=args.since, force=args.force))


def cmd_reparse(cfg: Config, args) -> int:
    return _report(reparse(cfg, args.ids or None))


def cmd_status(cfg: Config, args) -> int:
    conn = db.connect(cfg.db_path)
    try:
        total = conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
        print(f"database: {cfg.db_path}")
        print(f"activities: {total}")
        for r in conn.execute("SELECT sport, status, COUNT(*) n FROM activities "
                              "GROUP BY sport, status ORDER BY n DESC"):
            print(f"  {r['sport']:<20} {r['status']:<9} {r['n']}")
        last = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        if last:
            print(f"last sync: {last['started_at']} via {last['source']} - new {last['new']}, "
                  f"updated {last['updated']}, skipped {last['skipped']}, failed {last['failed']}")
        errors = conn.execute("SELECT * FROM ingest_errors ORDER BY last_seen DESC").fetchall()
        if errors:
            print(f"unresolved errors: {len(errors)}")
            for e in errors[:5]:
                print(f"  {e['activity_id']} (x{e['attempts']}): {e['error'][:100]}")
        rows = conn.execute("SELECT * FROM activities ORDER BY start_time_utc DESC LIMIT ?",
                            (args.n,)).fetchall()
        if rows:
            print(f"\nlatest {len(rows)}:")
            print(f"  {'id':<14} {'start (local)':<16} {'sport':<10} {'km':>6} {'time':>8} "
                  f"{'avgHR':>5}  name")
            for r in rows:
                when = (r["start_time_local"] or r["start_time_utc"] or "")[:16].replace("T", " ")
                km = f"{r['distance_m'] / 1000:.2f}" if r["distance_m"] else "-"
                hr = f"{r['avg_hr']:.0f}" if r["avg_hr"] else "-"
                print(f"  {r['activity_id']:<14} {when:<16} {r['sport'][:10]:<10} {km:>6} "
                      f"{_hms(r['timer_s'] or r['elapsed_s']):>8} {hr:>5}  {r['name'] or ''}")
    finally:
        conn.close()
    return 0


def cmd_show(cfg: Config, args) -> int:
    conn = db.connect(cfg.db_path)
    try:
        row = db.get_activity(conn, args.id)
        if row is None:
            print(f"no activity {args.id}")
            return 1
        skip = {"summary_json", "parse_warnings"}
        for key in row.keys():
            if key not in skip:
                print(f"{key:<26} {row[key]}")
        if row["parse_warnings"]:
            print("warnings:")
            for w in json.loads(row["parse_warnings"]):
                print(f"  - {w}")
        laps = conn.execute("SELECT COUNT(*) FROM laps WHERE activity_id = ?", (args.id,)).fetchone()[0]
        events = conn.execute("SELECT event, event_type, COUNT(*) n FROM events WHERE activity_id = ? "
                              "GROUP BY event, event_type", (args.id,)).fetchall()
        print(f"laps: {laps}")
        print("events: " + ", ".join(f"{e['event']}/{e['event_type']} x{e['n']}" for e in events))
        if row["stream_file"]:
            df = FileStore(cfg.data_dir).read_stream(row["stream_file"])
            print(f"\nstream: {len(df)} rows, column coverage:")
            for col in df.columns:
                print(f"  {col:<24} {df[col].notna().mean() * 100:5.1f}%")
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="runlab", description="Personal running analytics")
    p.add_argument("--config", default="config.toml", help="path to config.toml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("sync", help="fetch and store new activities")
    s.add_argument("--source", choices=("garmin", "folder"))
    s.add_argument("--path", help="folder of FIT/ZIP files (folder source)")
    s.add_argument("--since", type=_date, help="YYYY-MM-DD, overrides the automatic window")
    s.add_argument("--force", action="store_true", help="re-download and rebuild even if stored")
    s.set_defaults(func=cmd_sync)

    r = sub.add_parser("reparse", help="rebuild from archived FIT files")
    r.add_argument("ids", nargs="*", help="activity ids (default: all)")
    r.set_defaults(func=cmd_reparse)

    st = sub.add_parser("status", help="database overview")
    st.add_argument("-n", type=int, default=10, help="how many recent activities to list")
    st.set_defaults(func=cmd_status)

    sh = sub.add_parser("show", help="details for one activity")
    sh.add_argument("id")
    sh.set_defaults(func=cmd_show)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    try:
        cfg = load_config(args.config)
        return args.func(cfg, args)
    except (ConfigError, NotImplementedError, RuntimeError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

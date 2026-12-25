"""Command line: runlab [--config PATH] {sync, reparse, analyze, runs, lifts, strength, today, zones, dashboard, serve, status, show, eufy-login}."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .analysis.runner import AnalyzeResult, analyze, flags_of, run_table
from .analysis.zones import ZoneResolver, parse_garmin_zones, save_garmin_zones
from .config import Config, ConfigError, load_config
from .dashboard import build_dashboard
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


def _refresh_zones(cfg: Config, fetcher) -> None:
    """Store the Garmin profile's HR zones if they changed. Never fails the sync."""
    if not hasattr(fetcher, "fetch_hr_zones"):
        return
    try:
        parsed = parse_garmin_zones(fetcher.fetch_hr_zones())
        conn = db.connect(cfg.db_path)
        try:
            if save_garmin_zones(conn, parsed):
                print(f"heart-rate zones updated from Garmin: floors {parsed['floors']}")
        finally:
            conn.close()
    except Exception as exc:
        print(f"warning: could not read heart-rate zones from Garmin: {exc}", file=sys.stderr)


def _sync_wellness(cfg: Config, fetcher) -> None:
    """Sleep, HRV, resting HR and Body Battery (Garmin source only). Never fails the sync."""
    if not hasattr(fetcher, "fetch_sleep"):
        return
    from .wellness import sync_wellness
    try:
        result = sync_wellness(cfg, fetcher)
        print(f"wellness: {result.days} days" + (f"  ({len(result.errors)} lookups failed)" if result.errors else ""))
        for e in result.errors[:5]:
            print(f"  ! {e[:160]}", file=sys.stderr)
    except Exception as exc:
        print(f"warning: could not read sleep/HRV from Garmin: {exc}", file=sys.stderr)


def _sync_activity_days(cfg: Config, fetcher) -> None:
    """Daily steps and calories (Garmin source only). Never fails the sync."""
    if not hasattr(fetcher, "fetch_daily_summaries"):
        return
    from .nutrition import sync_activity_days
    try:
        print(f"steps and calories: {sync_activity_days(cfg, fetcher)} days")
    except Exception as exc:
        print(f"warning: could not read steps/calories from Garmin: {exc}", file=sys.stderr)


def _lyfta_enabled(cfg: Config) -> bool:
    value = cfg.lyfta.get("enabled", False)
    if not isinstance(value, bool):
        raise ConfigError("[lyfta] enabled must be true or false")
    return value


def _sync_lifts(cfg: Config, since=None, force: bool = False) -> int:
    from .lifts.lyfta import LyftaClient
    from .lifts.sync import sync_lifts
    result = sync_lifts(cfg, LyftaClient(cfg.lyfta), since=since.date() if since else None, force=force)
    print(f"lifts: new {result.new}  updated {result.updated}  unchanged {result.unchanged}  "
          f"failed {result.failed}  matched to Garmin {result.matched}  saved workouts {result.templates}")
    for wid, message in result.errors:
        print(f"  ! lift {wid}: {message}")
    return 1 if result.failed else 0


def _sync_weight(cfg: Config) -> int:
    """Weigh-ins from the Eufy scale, once `runlab eufy-login` has been run. Never stops the sync."""
    from . import weight
    if not weight.enabled(cfg):
        return 0
    try:
        result = weight.sync_weight(cfg)
    except Exception as exc:
        print(f"warning: Eufy weight sync failed: {exc}", file=sys.stderr)
        return 1
    print(f"weight: new {result.new}  total {result.total}")
    return 0


def cmd_eufy_login(cfg: Config, args) -> int:
    """Log in to EufyLife once; only the access token is stored, never the password."""
    import getpass

    from . import weight
    email = input("EufyLife email: ").strip()
    token = weight.login(email, getpass.getpass("EufyLife password (hidden while you type): "))
    latest = {w.profile: w for w in weight.fetch(token)}      # oldest first, so the newest wins
    profiles = sorted(latest.values(), key=lambda w: w.at, reverse=True)
    if len(profiles) > 1:
        print("Several people use this scale. Which one is you?")
        for i, w in enumerate(profiles, 1):
            print(f"  {i}) last weigh-in {w.at.astimezone():%Y-%m-%d %H:%M}, {w.kg:.1f} kg")
        choice = input("Number: ").strip()
        if not choice.isdecimal() or not 1 <= int(choice) <= len(profiles):
            print("error: not one of the numbers above, nothing saved", file=sys.stderr)
            return 2
        profiles = [profiles[int(choice) - 1]]
    if profiles:
        token["profile"] = profiles[0].profile
    weight.save_token(cfg, token)
    until = datetime.fromtimestamp(token["expires_at"])
    print(f"Logged in until about {until:%Y-%m-%d}. `runlab sync` now includes your weight.")
    code = _sync_weight(cfg)
    _rebuild_dashboard(cfg)
    return code


def cmd_sync(cfg: Config, args) -> int:
    code = 0
    if not args.lifts_only:
        fetcher = _fetcher(cfg, args.source, args.path)
        code = _report(sync(cfg, fetcher, since=args.since, force=args.force))
        _refresh_zones(cfg, fetcher)
        if not args.no_wellness:
            _sync_wellness(cfg, fetcher)
            _sync_activity_days(cfg, fetcher)
        code = max(code, _sync_weight(cfg))
    if args.lifts_only or (_lyfta_enabled(cfg) and not args.no_lifts):
        try:
            code = max(code, _sync_lifts(cfg, args.since, args.force))
        except Exception as exc:
            if args.lifts_only:
                raise
            print(f"warning: Lyfta sync failed: {exc}", file=sys.stderr)
            code = max(code, 1)
    if not args.no_analyze:
        code = max(code, _report_analyze(analyze(cfg)))
        _rebuild_dashboard(cfg)
    return code


def _rebuild_dashboard(cfg: Config) -> None:
    """Keep the dashboard current after sync/analyze. Never fails the command."""
    try:
        path = build_dashboard(cfg)
        print(f"dashboard: {path}")
    except Exception as exc:
        print(f"warning: could not rebuild the dashboard: {exc}", file=sys.stderr)


def cmd_dashboard(cfg: Config, args) -> int:
    path = build_dashboard(cfg)
    print(f"dashboard: {path}")
    if not args.no_open:
        import webbrowser
        webbrowser.open(path.resolve().as_uri())
    return 0


def cmd_serve(cfg: Config, args) -> int:
    from .dashboard.server import make_server
    path = build_dashboard(cfg)
    from .readiness.today import compute

    def today() -> dict:
        conn = db.connect(cfg.db_path)
        try:
            return compute(conn, cfg)
        finally:
            conn.close()

    from . import fatsecret
    from .nutrition import compute as compute_nutrition
    diary = fatsecret.Diary(cfg)

    def nutrition() -> dict:
        food, error = {}, None
        try:
            food = diary.days()
        except fatsecret.FatSecretError as exc:      # steps and burn are still worth showing
            error = str(exc)
        conn = db.connect(cfg.db_path)
        try:
            return compute_nutrition(conn, cfg, food, food_error=error)
        finally:
            conn.close()

    hosts = cfg.server.get("allowed_hosts", [])
    server = make_server(path.parent, Path(args.config).resolve(), port=args.port, today=today,
                         nutrition=nutrition if fatsecret.enabled(cfg) else None, extra_hosts=hosts)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"dashboard: {url}  (Refresh button syncs; Ctrl+C to stop)")
    for host in hosts:
        print(f"also at:   https://{host}/  (through your proxy, e.g. tailscale serve)")
    if not args.no_open:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_zones(cfg: Config, args) -> int:
    if args.refresh:
        from .ingest.garmin import GarminFetcher
        _refresh_zones(cfg, GarminFetcher(cfg.garmin))
    conn = db.connect(cfg.db_path)
    try:
        resolver = ZoneResolver(conn, cfg.athlete)
        zones = resolver.latest()
        if zones is None:
            print("no heart-rate zones yet: run `runlab zones --refresh` (Garmin) "
                  "or set [athlete] lthr / hr_zone_floors in config.toml")
            return 1
        print(f"zones in use: {zones.describe()}")
        names = ["below Z1", "Z1 recovery", "Z2 easy", "Z3 tempo", "Z4 threshold", "Z5 max"]
        bounds = [0, *zones.floors, None]
        for i, label in enumerate(names):
            lo, hi = bounds[i], bounds[i + 1]
            print(f"  {label:<13} {lo if i else '':>4}{'-' if i else '<'}{(hi - 1) if hi else '':<4} bpm")
        if resolver.override is None:
            print(f"Garmin zone sets stored: {len(resolver.history)}")
    finally:
        conn.close()
    return 0


def _report_analyze(result: AnalyzeResult) -> int:
    print(f"analyzed {result.analyzed}  weather {result.weather}  assessed {result.assessed}  "
          f"unchanged {result.skipped}  failed {result.failed}")
    for activity_id, message in result.errors:
        print(f"  ! {activity_id}: {message}")
    return 1 if result.failed else 0


def cmd_analyze(cfg: Config, args) -> int:
    code = _report_analyze(analyze(cfg, args.ids or None, force=args.force, weather=not args.no_weather))
    _rebuild_dashboard(cfg)
    return code


def _fmt(value, spec: str, width: int) -> str:
    return f"{value:{spec}}".rjust(width) if value is not None else "-".rjust(width)


def _pace(speed_mps) -> str:
    if not speed_mps:
        return "-"
    s = 1000 / speed_mps
    return f"{int(s // 60)}:{int(s % 60):02d}"


def cmd_runs(cfg: Config, args) -> int:
    conn = db.connect(cfg.db_path)
    try:
        rows = run_table(conn, args.n)
        if not rows:
            print("no analysed runs yet: run `runlab analyze`")
            return 0
        print(f"{'date':<10} {'km':>5} {'pace':>5} {'HR':>4} {'W':>4} {'EF':>5} {'EFpw':>5} "
              f"{'Pa:HR':>6} {'Pw:HR':>6} {'dew':>4}  {'type':<12} {'verdict':<7} {'EF±':>6}  name")
        for r in rows:
            when = (r["start_time_local"] or r["start_time_utc"] or "")[:10]
            km = r["distance_m"] / 1000 if r["distance_m"] else None
            dew = r["dew_point_c"] if r["w_status"] == "ok" else None
            run_type = r["run_type"] or "-"
            if r["type_source"] == "tag":
                run_type = "#" + run_type
            if "treadmill" in flags_of(r):
                run_type += " (tm)"
            print(f"{when:<10} {_fmt(km, '.1f', 5)} {_pace(r['avg_speed_mps']):>5} "
                  f"{_fmt(r['avg_hr'], '.0f', 4)} {_fmt(r['avg_power_w'], '.0f', 4)} "
                  f"{_fmt(r['ef_speed'], '.3f', 5)} {_fmt(r['ef_power'], '.3f', 5)} "
                  f"{_fmt(r['decoupling_speed_pct'], '.1f', 6)} {_fmt(r['decoupling_power_pct'], '.1f', 6)} "
                  f"{_fmt(dew, '.0f', 4)}  {run_type:<12} {r['verdict'] or '-':<7} "
                  f"{_fmt(r['ef_delta_pct'], '+.1f', 6)}  {r['name'] or ''}")
        print("\nEF = m/min per bpm, EFpw = W per bpm, Pa:HR / Pw:HR = decoupling % (< 5 is steady), "
              "dew = dew point °C.\ntype: #tag = from the run name, (tm) = treadmill. "
              "EF± = % vs similar recent runs. Details: runlab show <id>")
    finally:
        conn.close()
    return 0


def _strength(cfg: Config):
    from .lifts.analysis import StrengthSettings, load
    st = StrengthSettings.from_dict(cfg.lyfta.get("strength"))
    conn = db.connect(cfg.db_path)
    return conn, st, load(conn, st)


def cmd_lifts(cfg: Config, args) -> int:
    conn, _, workouts = _strength(cfg)
    try:
        if not workouts:
            print("no lifting workouts yet: set [lyfta] enabled = true and run `runlab sync --lifts-only`")
            return 0
        print(f"{'date':<10} {'title':<12} {'ex':>3} {'sets':>4} {'volume':>7} {'min':>4} {'HR':>4}  "
              f"{'verdict':<10} {'+/=/-':<7} PRs")
        for w in reversed(workouts[-args.n:]):
            c = w.counts()
            mins = w.duration_s / 60 if w.duration_s else None
            print(f"{w.when:%Y-%m-%d} {(w.title or '')[:12]:<12} {len(w.exercises):>3} {w.sets:>4} "
                  f"{w.volume:>7.0f} {_fmt(mins, '.0f', 4)} {_fmt(w.avg_hr, '.0f', 4)}  {w.verdict:<10} "
                  f"{c['progressed']}/{c['held']}/{c['regressed']:<3} {w.prs or ''}")
            if args.detail:
                for e in w.exercises:
                    ch = f"{e.change_pct:+.1f}%" if e.change_pct is not None else ""
                    top = f"{e.top_weight:g} kg x {e.top_reps:g}" if e.top_weight is not None else "-"
                    print(f"    {e.name[:30]:<30} {e.sets} sets  top {top:<14} e1RM {_fmt(e.best_e1rm, '.1f', 5)} "
                          f"{ch:>7}  {e.outcome}{'  PR' if e.pr else ''}")
        print("\nverdict: best estimated 1RM per exercise vs its previous session "
              "(+/=/- = exercises progressed/held/regressed).\nHR = matched Garmin strength session. "
              "--detail shows each exercise.")
    finally:
        conn.close()
    return 0


def cmd_strength(cfg: Config, args) -> int:
    from .lifts.analysis import exercise_status, groups_present, leg_work_before_runs, week_start, weekly_sets
    conn, st, workouts = _strength(cfg)
    try:
        if not workouts:
            print("no lifting workouts yet: run `runlab sync --lifts-only`")
            return 0
        print(f"{'exercise':<30} {'status':<12} {'n':>3} {'last':<10} {'last top set':<16} {'e1RM':>6} "
              f"{'best':>6} {'4wk':>6}  last PR")
        for s in exercise_status(workouts, st):
            if s.status == "inactive" and not args.all:
                continue
            print(f"{s.name[:30]:<30} {s.status:<12} {s.sessions:>3} {s.last:%Y-%m-%d} {s.last_top:<16} "
                  f"{_fmt(s.last_e1rm, '.1f', 6)} {_fmt(s.best_e1rm, '.1f', 6)} {_fmt(s.trend_pct, '+.1f', 6)}  "
                  f"{s.last_pr or '-'}{f' ({s.sessions_since_pr} since)' if s.sessions_since_pr else ''}")
        if not args.all:
            print("(exercises not done for 6+ weeks hidden: --all shows them)")

        weeks = weekly_sets(workouts)
        this_week = week_start(datetime.now(timezone.utc).date())
        recent = [this_week - timedelta(weeks=i) for i in range(args.weeks - 1, -1, -1)]
        groups = groups_present({k: v for k, v in weeks.items() if k in recent}) or groups_present(weeks)
        print(f"\nsets per muscle group, last {args.weeks} weeks (week starting Monday)")
        print(f"{'group':<12}" + "".join(f"{d:%m-%d}".rjust(7) for d in recent))
        for g in groups:
            print(f"{g:<12}" + "".join(str(weeks.get(d, {}).get(g, 0) or '.').rjust(7) for d in recent))

        legs = leg_work_before_runs(conn, workouts, st)
        last_leg = max((w.when for w in workouts if w.leg_sets >= st.leg_min_sets), default=None)
        print(f"\nlast leg session: {last_leg:%Y-%m-%d}" if last_leg else "\nno leg sessions logged")
        print(f"runs within {st.leg_hours:.0f} h of a leg session: {len(legs)}")
    finally:
        conn.close()
    return 0


STATUS_MARK = {"go": "GO  ", "caution": "OK? ", "wait": "WAIT"}


def _ruled_out(items: list[dict]) -> str:
    return ", ".join(f"{i['title']}{'' if i['status'] == 'wait' else ' (caution)'}" for i in items)


def cmd_today(cfg: Config, args) -> int:
    from .readiness.today import compute
    conn = db.connect(cfg.db_path)
    try:
        data = compute(conn, cfg)
    finally:
        conn.close()
    view = data["views"][0]
    at = datetime.fromisoformat(view["at"]).astimezone()
    body = view["body"]
    print(f"today ({at:%a %d %b}, judged for {at:%H:%M})  body: {body['state'].upper()}")
    for s in body["signals"]:
        print(f"  {s['name']:<14} {'+' if s['points'] > 0 else ''}{s['points'] if s['points'] else ' 0'}  {s['text']}")
    low = [m for m in view["muscles"] if m["pct"] < 90]
    if low:
        print("  muscles not yet ready: " + ", ".join(f"{m['group']} {m['pct']:.0f} %" for m in low))
    print("\nwhat fits:")
    for o in view["options"]:
        better = f"  (go in ~{o['better_in']:.0f} h)" if o["better_in"] else ""
        print(f"  {STATUS_MARK[o['status']]}  {o['title']:<38} {'; '.join(o['reasons'])}{better}")
        if o["kind"] != "rest":
            today = _ruled_out(o["rules_out_today"]) or "nothing"
            tomorrow = _ruled_out(o["rules_out_tomorrow"]) or "nothing"
            print(f"        if you do it, rules out  today: {today}  |  tomorrow: {tomorrow}")
        if args.notes and o["notes"]:
            print(f"        {'; '.join(o['notes'])}")
    week = data.get("week")
    if week:
        print("\nyour plan:")
        for d in week["days"]:
            items = [f"done: {x['title']}" for x in d["done"]]
            items += [f"{s['title']}{' (caution)' if s['status'] == 'caution' else ''}" for s in d["sessions"]]
            print(f"  {d['weekday'].capitalize()} {d['date'][5:]}  {', '.join(items) or 'rest'}")
        if week["missing"]:
            print(f"  could not fit: {', '.join(week['missing'])}")
    if not data["program"]:
        print("\nno Lyfta workouts in your program: check [plan] templates in config.toml and run `runlab sync`")
    return 0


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
        r = conn.execute("SELECT * FROM run_assessments WHERE activity_id = ?", (args.id,)).fetchone()
        if r:
            print(f"\nverdict: {r['verdict'].upper()} - {r['summary']}")
            print(f"  type: {r['run_type']} ({r['type_source']}: {r['type_reason']})")
            for c in json.loads(r["checks"] or "[]"):
                print(f"  [{c['status']:<4}] {c['name']}: {c['message']}")
            if r["time_in_zones"]:
                tiz = json.loads(r["time_in_zones"])
                print("  time in zones: " + "  ".join(
                    f"{'<Z1' if i == 0 else f'Z{i}'} {s:.0%}" for i, s in enumerate(tiz["shares"])))
        m = conn.execute("SELECT * FROM run_metrics WHERE activity_id = ?", (args.id,)).fetchone()
        if m:
            print("\nrun metrics (analysis window):")
            for key in m.keys():
                if key not in ("activity_id",):
                    print(f"  {key:<24} {m[key]}")
        w = conn.execute("SELECT * FROM weather WHERE activity_id = ?", (args.id,)).fetchone()
        if w:
            print("\nweather:")
            for key in w.keys():
                if key != "activity_id" and w[key] is not None:
                    print(f"  {key:<24} {w[key]}")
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
    s.add_argument("--no-analyze", action="store_true", help="skip `analyze` after syncing")
    s.add_argument("--no-lifts", action="store_true", help="skip the Lyfta sync")
    s.add_argument("--no-wellness", action="store_true", help="skip sleep, HRV, resting HR, Body Battery, steps and calories")
    s.add_argument("--lifts-only", action="store_true", help="only sync Lyfta lifting workouts")
    s.set_defaults(func=cmd_sync)

    a = sub.add_parser("analyze", help="compute run metrics (EF, decoupling) and weather")
    a.add_argument("ids", nargs="*", help="activity ids (default: all runs that need it)")
    a.add_argument("--force", action="store_true", help="recompute everything, refetch weather")
    a.add_argument("--no-weather", action="store_true", help="skip the weather lookup")
    a.set_defaults(func=cmd_analyze)

    rn = sub.add_parser("runs", help="table of analysed runs")
    rn.add_argument("-n", type=int, default=20, help="how many recent runs to list")
    rn.set_defaults(func=cmd_runs)

    z = sub.add_parser("zones", help="heart-rate zones in use")
    z.add_argument("--refresh", action="store_true", help="read the zones from your Garmin profile now")
    z.set_defaults(func=cmd_zones)

    d = sub.add_parser("dashboard", help="build the local HTML dashboard and open it")
    d.add_argument("--no-open", action="store_true", help="only build it, don't open the browser")
    d.set_defaults(func=cmd_dashboard)

    sv = sub.add_parser("serve", help="serve the dashboard locally, with a Refresh button that syncs")
    sv.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default 8765)")
    sv.add_argument("--no-open", action="store_true", help="don't open the browser")
    sv.set_defaults(func=cmd_serve)

    lf = sub.add_parser("lifts", help="recent Lyfta lifting workouts")
    lf.add_argument("-n", type=int, default=20, help="how many recent workouts to list")
    lf.add_argument("--detail", action="store_true", help="show each exercise")
    lf.set_defaults(func=cmd_lifts)

    sg = sub.add_parser("strength", help="per-exercise progress, weekly sets per muscle, leg work before runs")
    sg.add_argument("--weeks", type=int, default=6, help="weeks of muscle-group sets to show")
    sg.add_argument("--all", action="store_true", help="include exercises not done recently")
    sg.set_defaults(func=cmd_strength)

    td = sub.add_parser("today", help="whole-body recovery and which workouts fit now")
    td.add_argument("--notes", action="store_true", help="show notes (when you last did each option)")
    td.set_defaults(func=cmd_today)

    eu = sub.add_parser("eufy-login", help="connect your Eufy scale (asks for the EufyLife password, stores only a token)")
    eu.set_defaults(func=cmd_eufy_login)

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

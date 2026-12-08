"""Synthetic FIT activities for tests, built with fit-tool."""
from __future__ import annotations

import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.activity_message import ActivityMessage
from fit_tool.profile.messages.event_message import EventMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.profile_type import (Event, EventType, FileType, LapTrigger, Manufacturer,
                                           Sport, SubSport)

FIT_EPOCH_UNIX = 631065600
RIYADH = 3 * 3600


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def make_fit(
    start: datetime = datetime(2026, 12, 8, 3, 10, tzinfo=timezone.utc),
    minutes: int = 40,
    speed: float = 2.08,          # ~8:00 /km
    sport: Sport = Sport.RUNNING,
    pause_at_s: int | None = 600, # 60 s pause (timer stopped, no records)
    hr_base: int = 140,
    with_session: bool = True,
) -> bytes:
    b = FitFileBuilder(auto_define=True, min_string_size=50)

    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = Manufacturer.GARMIN.value
    fid.product = 3990
    fid.serial_number = 0x1234
    fid.time_created = _ms(start)
    b.add(fid)

    ev = EventMessage()
    ev.event, ev.event_type, ev.timestamp = Event.TIMER, EventType.START, _ms(start)
    b.add(ev)

    total = minutes * 60
    distance, t, lap_start, lap_dist0, laps = 0.0, 0, start, 0.0, []
    timer_s = 0
    while t <= total:
        if pause_at_s is not None and t == pause_at_s:
            stop = EventMessage(); stop.event, stop.event_type = Event.TIMER, EventType.STOP_ALL
            stop.timestamp = _ms(start + timedelta(seconds=t)); b.add(stop)
            t += 60
            go = EventMessage(); go.event, go.event_type = Event.TIMER, EventType.START
            go.timestamp = _ms(start + timedelta(seconds=t)); b.add(go)
            continue
        ts = start + timedelta(seconds=t)
        r = RecordMessage()
        r.timestamp = _ms(ts)
        r.distance = distance
        r.enhanced_speed = speed
        r.heart_rate = min(200, hr_base + t // 120)   # slow cardiac drift
        r.cadence = 82
        r.fractional_cadence = 0.5
        r.enhanced_altitude = 600.0 + (t % 300) / 10
        r.position_lat = 24.7136 + distance / 111_000
        r.position_long = 46.6753
        b.add(r)
        if distance - lap_dist0 >= 1000 or t == total:
            lap = LapMessage()
            lap.timestamp = _ms(ts); lap.start_time = _ms(lap_start)
            lap.total_elapsed_time = (ts - lap_start).total_seconds()
            lap.total_timer_time = lap.total_elapsed_time
            lap.total_distance = distance - lap_dist0
            lap.avg_heart_rate = hr_base; lap.lap_trigger = LapTrigger.DISTANCE
            b.add(lap)
            laps.append(lap)
            lap_start, lap_dist0 = ts, distance
        distance += speed
        t += 1
        timer_s += 1

    end = start + timedelta(seconds=total)
    stop = EventMessage(); stop.event, stop.event_type = Event.TIMER, EventType.STOP_ALL
    stop.timestamp = _ms(end); b.add(stop)

    if with_session:
        s = SessionMessage()
        s.timestamp = _ms(end); s.start_time = _ms(start)
        s.sport = sport
        s.sub_sport = SubSport.GENERIC
        s.total_elapsed_time = float(total)
        s.total_timer_time = float(timer_s)
        s.total_distance = distance
        s.enhanced_avg_speed = speed
        s.avg_heart_rate = hr_base + 10
        s.max_heart_rate = hr_base + total // 120
        s.total_ascent = 30
        b.add(s)

    a = ActivityMessage()
    a.timestamp = _ms(end)
    a.local_timestamp = int(end.timestamp()) - FIT_EPOCH_UNIX + RIYADH
    a.num_sessions = 1
    b.add(a)
    return b.build().to_bytes()


def zip_bytes(fit: bytes, name: str = "123_ACTIVITY.fit") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, fit)
    return buf.getvalue()


@pytest.fixture
def workspace(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[paths]\ndata_dir = "data"\n'
        '[weather]\nenabled = false\n'     # tests never call the real weather API
        '[sync]\nsource = "folder"\nfolder = "inbox"\n',  # last, so tests can append sync keys
        encoding="utf-8",
    )
    return tmp_path, inbox, cfg_path

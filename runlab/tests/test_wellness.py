"""Garmin wellness: parsing and the daily table."""
from datetime import date, datetime, timezone

from runlab.config import load_config
from runlab.store import db
from runlab.wellness import parse_body_battery, parse_hrv, parse_sleep, recent, sync_wellness

TODAY = date(2026, 12, 10)
MS = int(datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc).timestamp() * 1000)


def sleep_item(day, hours=6.0, score=70):
    return {"calendarDate": day, "sleepTimeSeconds": hours * 3600, "deepSleepSeconds": 3000, "remSleepSeconds": 2800,
            "awakeSleepSeconds": 900, "sleepEndTimestampGMT": MS, "sleepScores": {"overall": {"value": score}},
            "sleepNeed": {"baseline": 480, "actual": 500}}


class FakeWellness:
    def __init__(self, fail=()):
        self.fail = set(fail)
        self.hr_days = []

    def fetch_sleep(self, start, end):
        if "sleep" in self.fail:
            raise RuntimeError("boom")
        return [sleep_item("2026-12-09", 7.5), sleep_item("2026-12-10", 5.0, 54)]

    def fetch_hrv(self, start, end):
        if "hrv" in self.fail:
            raise RuntimeError("no hrv")
        return {"hrvSummaries": [{"calendarDate": "2026-12-10", "lastNightAvg": 47, "weeklyAvg": 48, "status": "BALANCED",
                                  "baseline": {"balancedLow": 47, "balancedUpper": 55}}]}

    def fetch_body_battery(self, start, end):
        return [{"date": "2026-12-10", "charged": 47, "drained": 20,
                 "bodyBatteryValuesArray": [[MS, 11], [MS + 3_600_000, 58], [MS + 7_200_000, 49]]}]

    def fetch_resting_hr(self, day):
        self.hr_days.append(day)
        return {"calendarDate": day.isoformat(), "restingHeartRate": 57, "lastSevenDaysAvgRestingHeartRate": 54}


def test_parsers_take_what_is_there():
    s = parse_sleep([sleep_item("2026-12-10", 5.0, 54), {"calendarDate": "2026-12-08"}, "junk"])
    assert list(s) == ["2026-12-10"]                                  # a night without sleep time is skipped
    assert s["2026-12-10"]["sleep_s"] == 18000 and s["2026-12-10"]["sleep_need_s"] == 30000
    assert s["2026-12-10"]["sleep_score"] == 54 and s["2026-12-10"]["sleep_end_utc"].startswith("2026-12-10T03:00")
    h = parse_hrv({"hrvSummaries": [{"calendarDate": "2026-12-10", "lastNightAvg": 47}]})
    assert h["2026-12-10"]["hrv_night"] == 47 and h["2026-12-10"]["hrv_low"] is None
    assert parse_hrv(None) == {} and parse_sleep({"error": 1}) == {}
    b = parse_body_battery([{"date": "2026-12-10", "bodyBatteryValuesArray": [[MS, 11], [MS + 1000, 58], ["x", 3]]}])
    assert b["2026-12-10"]["bb_high"] == 58 and b["2026-12-10"]["bb_last"] == 58


def test_sync_stores_days_and_survives_a_failing_source(workspace):
    cfg = load_config(workspace[2])
    fake = FakeWellness(fail={"hrv"})
    r = sync_wellness(cfg, fake, today=TODAY)
    assert len(fake.hr_days) == 28 and any("hrv" in e for e in r.errors)  # first sync: 4 weeks
    conn = db.connect(cfg.db_path)
    rows = {w["day"]: w for w in recent(conn, today=TODAY)}
    assert rows["2026-12-10"]["sleep_s"] == 18000 and rows["2026-12-10"]["rhr"] == 57
    assert rows["2026-12-10"]["bb_high"] == 58 and rows["2026-12-10"]["hrv_night"] is None
    conn.close()

    fake2 = FakeWellness()                                         # next sync: only the last days, HRV fills in
    sync_wellness(cfg, fake2, today=TODAY)
    assert fake2.hr_days[0] == date(2026, 12, 8)
    conn = db.connect(cfg.db_path)
    row = {w["day"]: w for w in recent(conn, today=TODAY)}["2026-12-10"]
    assert row["hrv_night"] == 47 and row["hrv_low"] == 47 and row["sleep_score"] == 54
    conn.close()

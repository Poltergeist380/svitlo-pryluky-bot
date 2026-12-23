"""Unit tests for schedule parsing, Tuya signing, reminders, and power state transitions."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any

from bot import BotConfig, run_cycle
from schedule_client import (
    KYIV_TZ,
    DaySchedule,
    ScheduleSnapshot,
    TimeInterval,
    build_continuous_outages,
    describe_schedule_context,
    parse_queue_hours,
    parse_schedule_payload,
)
from tuya_client import PlugStatus, TuyaApiError, compute_tuya_signature


class FakeNotifier:
    def __init__(self, commands: list[Any] | None = None) -> None:
        self.messages: list[str] = []
        self._commands = commands or []

    def send_message(self, text: str, disable_notification: bool = False) -> bool:
        self.messages.append(text)
        return True

    def poll_commands(self, offset: int | None = None) -> tuple[list[Any], int | None]:
        return self._commands, offset


class FakePlugClient:
    def __init__(self, status: PlugStatus | None = None, error: Exception | None = None) -> None:
        self.status = status
        self.error = error

    def get_plug_status(self, device_id: str) -> PlugStatus:
        if self.error is not None:
            raise self.error
        assert self.status is not None
        return self.status


def _make_snapshot(
    day_schedules: dict[date, DaySchedule],
    attention: str | None = None,
) -> ScheduleSnapshot:
    return ScheduleSnapshot(
        source_name="test-source",
        last_updated_iso="2026-12-23T00:05:00Z",
        fact_update_label="23.12.2026 02:05",
        queue_id="6.2",
        days=day_schedules,
        attention=attention,
    )


class ScheduleParsingTests(unittest.TestCase):
    def test_parse_queue_hours_half_hour_edges(self) -> None:
        # Matches real Chernihivoblenergo 6.2 schedule for 2026-12-23
        hours = {str(h): "yes" for h in range(1, 25)}
        hours["4"] = "second"  # 03:30-04:00
        hours["5"] = "no"      # 04:00-05:00
        hours["6"] = "no"      # 05:00-06:00
        hours["7"] = "no"      # 06:00-07:00
        hours["15"] = "no"     # 14:00-15:00
        hours["16"] = "no"     # 15:00-16:00
        hours["17"] = "no"     # 16:00-17:00
        hours["18"] = "no"     # 17:00-18:00

        sched = parse_queue_hours(date(2026, 12, 23), "6.2", hours)
        self.assertEqual([iv.format_range() for iv in sched.off_intervals], ["03:30 – 07:00", "14:00 – 18:00"])
        self.assertEqual(sched.total_off_minutes, 450)
        self.assertEqual(sched.maybe_intervals, ())

    def test_parse_first_and_maybe_slots(self) -> None:
        hours = {str(h): "yes" for h in range(1, 25)}
        hours["10"] = "no"
        hours["11"] = "first"   # 10:00-10:30
        hours["20"] = "msecond" # 19:30-20:00
        hours["21"] = "maybe"   # 20:00-21:00

        sched = parse_queue_hours(date(2026, 12, 23), "6.2", hours)
        self.assertEqual([iv.format_range() for iv in sched.off_intervals], ["09:00 – 10:30"])
        self.assertEqual([iv.format_range() for iv in sched.maybe_intervals], ["19:30 – 21:00"])

    def test_cross_midnight_merging(self) -> None:
        d1 = date(2026, 12, 23)
        d2 = date(2026, 12, 24)
        s1 = DaySchedule(d1, "6.2", (TimeInterval(44, 48),), ())  # 22:00-24:00
        s2 = DaySchedule(d2, "6.2", (TimeInterval(0, 4),), ())    # 00:00-02:00
        merged = build_continuous_outages({d1: s1, d2: s2})
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].start_dt, datetime(2026, 12, 23, 22, 0, tzinfo=KYIV_TZ))
        self.assertEqual(merged[0].end_dt, datetime(2026, 12, 24, 2, 0, tzinfo=KYIV_TZ))
        self.assertFalse(merged[0].continues_after_data)

    def test_parse_schedule_payload(self) -> None:
        ts = str(int(datetime(2026, 12, 23, 0, 0, tzinfo=KYIV_TZ).timestamp()))
        payload = {
            "lastUpdated": "2026-12-22T22:01:21Z",
            "attention": "Аварійні відключення",
            "fact": {
                "update": "22.12.2026 21:37",
                "data": {
                    ts: {
                        "GPV6.2": {str(h): ("no" if h in (15, 16) else "yes") for h in range(1, 25)}
                    }
                },
            },
        }
        snap = parse_schedule_payload(payload, "mirror", queue_id="6.2")
        self.assertEqual(snap.attention, "Аварійні відключення")
        self.assertIn(date(2026, 12, 23), snap.days)
        self.assertEqual(snap.days[date(2026, 12, 23)].to_signature()["off"], [["14:00", "16:00"]])


class TuyaSignatureTests(unittest.TestCase):
    def test_signature_is_uppercase_64_hex_and_deterministic(self) -> None:
        sig1 = compute_tuya_signature(
            access_id="my_client_id",
            access_secret="my_secret",
            method="GET",
            path_with_query="/v1.0/token?grant_type=1",
            timestamp_ms="1700000000000",
        )
        sig2 = compute_tuya_signature(
            access_id="my_client_id",
            access_secret="my_secret",
            method="GET",
            path_with_query="/v1.0/token?grant_type=1",
            timestamp_ms="1700000000000",
        )
        self.assertEqual(sig1, sig2)
        self.assertEqual(len(sig1), 64)
        self.assertEqual(sig1, sig1.upper())


class BotWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmpdir.name) / "bot_state.json"
        self.config = BotConfig(
            city_name="Прилуки",
            queue_id="6.2",
            remind_minutes=30,
            morning_summary_hour=7,
            tuya_access_id="id",
            tuya_access_secret="secret",
            tuya_device_id="dev123",
            state_path=self.state_path,
        )
        self.config_no_tuya = BotConfig(
            city_name="Прилуки",
            queue_id="6.2",
            remind_minutes=30,
            morning_summary_hour=7,
            state_path=self.state_path,
        )
        self.today = date(2026, 12, 23)
        self.day_sched = DaySchedule(
            self.today,
            "6.2",
            off_intervals=(TimeInterval(7, 14), TimeInterval(28, 36)),  # 03:30-07:00, 14:00-18:00
            maybe_intervals=(),
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_first_run_sends_single_welcome_no_false_alerts(self) -> None:
        tg = FakeNotifier()
        plug = FakePlugClient(PlugStatus("dev123", "Розетка", online=True, voltage_v=225.4))
        snap = _make_snapshot({self.today: self.day_sched})

        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 13, 45, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=plug,
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("запущено", tg.messages[0])
        self.assertIn("225.4 В", tg.messages[0])
        self.assertIn("14:00 – 18:00", tg.messages[0])

    def test_plug_transitions_and_api_error_resilience(self) -> None:
        snap = _make_snapshot({self.today: self.day_sched})
        tg = FakeNotifier()

        # Initialize at 13:00 with power ON
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 13, 0, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=True, voltage_v=224.0)),
            notifier=tg,
        )
        tg.messages.clear()

        # Tuya API error must NOT report power loss!
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 13, 10, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(error=TuyaApiError("timeout")),
            notifier=tg,
        )
        self.assertEqual(tg.messages, [])

        # Power goes OFF at 14:02 (matches scheduled 14:00-18:00)
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 14, 2, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=False)),
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("Світло ЗНИКЛО", tg.messages[0])
        self.assertIn("14:00 – 18:00", tg.messages[0])
        tg.messages.clear()

        # Power returns at 18:03
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 18, 3, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=True, voltage_v=227.8)),
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("Світло З'ЯВИЛОСЬ", tg.messages[0])
        self.assertIn("4 год 1 хв", tg.messages[0])
        self.assertIn("227.8 В", tg.messages[0])

    def test_reminders_fire_once_before_outage_and_return(self) -> None:
        snap = _make_snapshot({self.today: self.day_sched})
        tg = FakeNotifier()

        # Initialize at 12:00
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 12, 0, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=True)),
            notifier=tg,
        )
        tg.messages.clear()

        # 13:34 (26 min before 14:00) -> fires pre-outage reminder
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 13, 34, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=True)),
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("Через ~26 хв планове відключення", tg.messages[0])
        tg.messages.clear()

        # 13:45 (15 min before 14:00) -> must NOT duplicate
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 13, 45, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=True)),
            notifier=tg,
        )
        self.assertEqual(tg.messages, [])

        # 17:38 (22 min before 18:00 return) -> fires power return reminder
        run_cycle(
            self.config,
            now_kyiv=datetime(2026, 12, 23, 17, 38, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=FakePlugClient(PlugStatus("dev123", "Розетка", online=True)),
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("має повернутися світло", tg.messages[0])

    def test_schedule_change_and_tomorrow_arrival(self) -> None:
        snap1 = _make_snapshot({self.today: self.day_sched})
        tg = FakeNotifier()

        run_cycle(
            self.config_no_tuya,
            now_kyiv=datetime(2026, 12, 23, 10, 0, tzinfo=KYIV_TZ),
            snapshot=snap1,
            plug_client=None,
            notifier=tg,
        )
        tg.messages.clear()

        # Schedule changes for today AND tomorrow appears
        updated_today = DaySchedule(
            self.today,
            "6.2",
            off_intervals=(TimeInterval(7, 14), TimeInterval(30, 38)),  # shifted to 15:00-19:00
            maybe_intervals=(),
        )
        tomorrow = date(2026, 12, 24)
        tomorrow_sched = DaySchedule(
            tomorrow,
            "6.2",
            off_intervals=(TimeInterval(16, 22),),  # 08:00-11:00
            maybe_intervals=(),
        )
        snap2 = _make_snapshot({self.today: updated_today, tomorrow: tomorrow_sched})

        run_cycle(
            self.config_no_tuya,
            now_kyiv=datetime(2026, 12, 23, 21, 0, tzinfo=KYIV_TZ),
            snapshot=snap2,
            plug_client=None,
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 2)
        self.assertIn("ЗМІНИВСЯ графік на сьогодні", tg.messages[0])
        self.assertIn("15:00 – 19:00", tg.messages[0])
        self.assertIn("З'явився графік на завтра", tg.messages[1])
        self.assertIn("08:00 – 11:00", tg.messages[1])

    def test_morning_summary_fires_once_at_7am(self) -> None:
        snap = _make_snapshot({self.today: self.day_sched})
        tg = FakeNotifier()

        # Initialize at 06:30 (before 07:00)
        run_cycle(
            self.config_no_tuya,
            now_kyiv=datetime(2026, 12, 23, 6, 30, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=None,
            notifier=tg,
        )
        tg.messages.clear()

        # 07:06 -> morning summary fires
        run_cycle(
            self.config_no_tuya,
            now_kyiv=datetime(2026, 12, 23, 7, 6, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=None,
            notifier=tg,
        )
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("Доброго ранку", tg.messages[0])
        tg.messages.clear()

        # 07:15 -> does not fire again
        run_cycle(
            self.config_no_tuya,
            now_kyiv=datetime(2026, 12, 23, 7, 15, tzinfo=KYIV_TZ),
            snapshot=snap,
            plug_client=None,
            notifier=tg,
        )
        self.assertEqual(tg.messages, [])

    def test_unexpected_outage_context(self) -> None:
        snap = _make_snapshot({self.today: self.day_sched})
        ctx = describe_schedule_context(
            snap,
            now_kyiv=datetime(2026, 12, 23, 11, 0, tzinfo=KYIV_TZ),
            is_power_on=False,
        )
        self.assertIn("Поза графіком", ctx)


if __name__ == "__main__":
    unittest.main()

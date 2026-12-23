"""24/7 Power Outage & Smart Life Plug Monitor Bot for Pryluky (Queue 6.2).

Combines:
1. Chernihivoblenergo (Чернігівобленерго) hourly outage schedules for queue 6.2
   (schedule changes, tomorrow's schedule arrival, 15-30 min pre-outage &
   pre-return reminders, morning 07:00 summary, and emergency attention notices).
2. Real-time home power detection via Smart Life / Tuya Cloud smart plug
   online status, enriched with outage duration, optional voltage telemetry,
   and cross-reference against the official queue schedule.
"""

from __future__ import annotations

import argparse
import html
import logging
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from notifier import TelegramNotifier
from schedule_client import (
    KYIV_TZ,
    DaySchedule,
    ScheduleSnapshot,
    build_continuous_outages,
    describe_schedule_context,
    fetch_latest_schedule,
    format_day_schedule_lines,
    format_duration_ua,
)
from state_store import DEFAULT_STATE_PATH, load_state, prune_state, save_state
from tuya_client import PlugStatus, TuyaApiError, TuyaCloudClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("svitlo-bot")


@dataclass(frozen=True)
class BotConfig:
    city_name: str = "Прилуки"
    region_name: str = "Чернігівська обл."
    queue_id: str = "6.2"
    remind_minutes: int = 30
    morning_summary_hour: int = 7
    tuya_region: str = "eu"
    tuya_access_id: str = ""
    tuya_access_secret: str = ""
    tuya_device_id: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    state_path: Path = DEFAULT_STATE_PATH

    @property
    def tuya_configured(self) -> bool:
        return bool(self.tuya_access_id and self.tuya_access_secret and self.tuya_device_id)

    @classmethod
    def from_env(cls) -> BotConfig:
        def _env_int(name: str, default: int) -> int:
            raw = os.getenv(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        return cls(
            city_name=os.getenv("CITY_NAME", "Прилуки").strip() or "Прилуки",
            region_name=os.getenv("REGION_NAME", "Чернігівська обл.").strip() or "Чернігівська обл.",
            queue_id=os.getenv("QUEUE_ID", "6.2").strip() or "6.2",
            remind_minutes=max(5, min(60, _env_int("REMIND_MINUTES", 30))),
            morning_summary_hour=max(0, min(23, _env_int("MORNING_SUMMARY_HOUR", 7))),
            tuya_region=os.getenv("TUYA_REGION", "eu").strip() or "eu",
            tuya_access_id=os.getenv("TUYA_ACCESS_ID", "").strip(),
            tuya_access_secret=os.getenv("TUYA_ACCESS_SECRET", "").strip(),
            tuya_device_id=os.getenv("TUYA_DEVICE_ID", "").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            state_path=Path(os.getenv("STATE_PATH", str(DEFAULT_STATE_PATH))),
        )


def _format_day_heading(day_sched: DaySchedule, today: date) -> str:
    if day_sched.day == today:
        label = "Сьогодні"
    elif day_sched.day == today + timedelta(days=1):
        label = "Завтра"
    else:
        label = day_sched.date_ua
    return f"📅 <b>{label} ({day_sched.date_ua})</b>"


def _format_plug_status_block(plug_state: dict[str, Any], plug_live: PlugStatus | None, now_kyiv: datetime) -> str:
    online = plug_live.online if plug_live is not None else plug_state.get("online")
    if online is None:
        return "🔌 Смарт-розетка: <i>не підключена</i>"

    icon = "🟢 <b>Світло Є</b>" if online else "🔴 <b>Світла НЕМАЄ</b>"
    parts = [f"🔌 Вдома зараз: {icon}"]

    changed_at_iso = plug_state.get("changed_at")
    if isinstance(changed_at_iso, str):
        try:
            changed_dt = datetime.fromisoformat(changed_at_iso)
            elapsed_min = max(0, int((now_kyiv - changed_dt).total_seconds() // 60))
            if elapsed_min > 0:
                parts.append(f"⏱ Триває: <b>{format_duration_ua(elapsed_min)}</b> (з {changed_dt.astimezone(KYIV_TZ).strftime('%H:%M')})")
        except ValueError:
            pass

    voltage = plug_live.voltage_v if plug_live is not None else plug_state.get("last_voltage_v")
    if online and voltage is not None:
        parts.append(f"⚡ Напруга: <b>{voltage:.1f} В</b>")

    return "\n".join(parts)


def build_status_message(
    config: BotConfig,
    snapshot: ScheduleSnapshot | None,
    plug_state: dict[str, Any],
    plug_live: PlugStatus | None,
    now_kyiv: datetime,
    title: str = "💡 Статус світла",
) -> str:
    """Build a complete status & schedule overview message."""
    today = now_kyiv.date()
    tomorrow = today + timedelta(days=1)

    lines = [
        f"<b>{html.escape(title)} — {html.escape(config.city_name)} (черга {html.escape(config.queue_id)})</b>",
        f"🕐 {now_kyiv.strftime('%H:%M, %d.%m.%Y')}",
        "",
        _format_plug_status_block(plug_state, plug_live, now_kyiv),
    ]

    online_now = plug_live.online if plug_live is not None else plug_state.get("online")
    if online_now is not None and snapshot is not None:
        lines.append(describe_schedule_context(snapshot, now_kyiv, is_power_on=bool(online_now)))

    if snapshot is None:
        lines.extend(["", "⚠️ Не вдалося завантажити графік Чернігівобленерго."])
    else:
        today_sched = snapshot.days.get(today)
        tomorrow_sched = snapshot.days.get(tomorrow)
        if today_sched:
            lines.extend(["", _format_day_heading(today_sched, today), format_day_schedule_lines(today_sched)])
        else:
            lines.extend(["", f"📅 <b>Сьогодні ({today.strftime('%d.%m.%Y')})</b>", "ℹ️ Графік ще не опубліковано"])

        if tomorrow_sched:
            lines.extend(["", _format_day_heading(tomorrow_sched, today), format_day_schedule_lines(tomorrow_sched)])

        if snapshot.attention:
            lines.extend(["", f"🚨 <b>Увага:</b> {html.escape(snapshot.attention)}"])

        if snapshot.fact_update_label:
            lines.extend(["", f"<i>Оновлено обленерго: {html.escape(snapshot.fact_update_label)} ({html.escape(snapshot.source_name)})</i>"])

    return "\n".join(lines)


def build_schedule_only_message(
    config: BotConfig,
    snapshot: ScheduleSnapshot | None,
    now_kyiv: datetime,
    title: str = "📋 Графік відключень",
) -> str:
    """Build schedule-only overview for today and tomorrow."""
    today = now_kyiv.date()
    tomorrow = today + timedelta(days=1)
    lines = [
        f"<b>{html.escape(title)} — {html.escape(config.city_name)} (черга {html.escape(config.queue_id)})</b>",
    ]
    if snapshot is None:
        lines.append("⚠️ Не вдалося завантажити графік Чернігівобленерго.")
        return "\n".join(lines)

    today_sched = snapshot.days.get(today)
    tomorrow_sched = snapshot.days.get(tomorrow)
    if today_sched:
        lines.extend(["", _format_day_heading(today_sched, today), format_day_schedule_lines(today_sched)])
    else:
        lines.extend(["", f"📅 <b>Сьогодні ({today.strftime('%d.%m.%Y')})</b>", "ℹ️ Дані на сьогодні відсутні"])

    if tomorrow_sched:
        lines.extend(["", _format_day_heading(tomorrow_sched, today), format_day_schedule_lines(tomorrow_sched)])

    if snapshot.attention:
        lines.extend(["", f"🚨 <b>Увага:</b> {html.escape(snapshot.attention)}"])

    if snapshot.fact_update_label:
        lines.extend(["", f"<i>Оновлено: {html.escape(snapshot.fact_update_label)}</i>"])

    return "\n".join(lines)


def _process_plug_check(
    config: BotConfig,
    state: dict[str, Any],
    snapshot: ScheduleSnapshot | None,
    plug_client: TuyaCloudClient | None,
    notifier: TelegramNotifier,
    now_kyiv: datetime,
    suppress_alerts: bool,
) -> PlugStatus | None:
    """Poll Smart Life plug status and send instant power ON/OFF transition alerts."""
    if plug_client is None:
        return None

    plug_state = state["plug"]
    try:
        status = plug_client.get_plug_status(config.tuya_device_id)
    except TuyaApiError as exc:
        plug_state["error_streak"] = int(plug_state.get("error_streak") or 0) + 1
        logger.warning("Smart Life plug check failed (streak=%d): %s", plug_state["error_streak"], exc)
        # Alert once after ~30 min of continuous Tuya API failures (never treat API error as power off)
        if plug_state["error_streak"] >= 6 and not plug_state.get("error_alerted") and not suppress_alerts:
            notifier.send_message(
                "⚠️ <b>Не вдається перевірити смарт-розетку Smart Life</b>\n"
                f"Помилка Tuya API триває вже {plug_state['error_streak']} перевірок поспіль:\n"
                f"<code>{html.escape(str(exc))}</code>\n"
                "Перевірте ключі Tuya IoT або термін дії підписки IoT Core."
            )
            plug_state["error_alerted"] = True
        return None

    # API succeeded — reset error counters
    if plug_state.get("error_alerted") and not suppress_alerts:
        notifier.send_message("✅ Зв'язок із хмарою Smart Life / Tuya відновлено.")
    plug_state["error_streak"] = 0
    plug_state["error_alerted"] = False
    plug_state["device_name"] = status.device_name
    if status.voltage_v is not None:
        plug_state["last_voltage_v"] = status.voltage_v

    prev_online = plug_state.get("online")
    if prev_online is None:
        plug_state["online"] = status.online
        plug_state["changed_at"] = now_kyiv.isoformat()
        logger.info("Initialized Smart Life plug state.")
        return status

    if bool(prev_online) != status.online:
        duration_line = ""
        prev_changed = plug_state.get("changed_at")
        if isinstance(prev_changed, str):
            try:
                prev_dt = datetime.fromisoformat(prev_changed)
                elapsed_min = max(1, int(round((now_kyiv - prev_dt).total_seconds() / 60)))
                label = "Було зі світлом" if not status.online else "Було без світла"
                duration_line = f"⏱ {label}: <b>{format_duration_ua(elapsed_min)}</b>"
            except ValueError:
                pass

        plug_state["online"] = status.online
        plug_state["changed_at"] = now_kyiv.isoformat()

        if not suppress_alerts:
            context_line = describe_schedule_context(snapshot, now_kyiv, is_power_on=status.online)
            if status.online:
                msg_lines = [
                    "🟢 <b>Світло З'ЯВИЛОСЬ вдома!</b>",
                    f"🕐 {now_kyiv.strftime('%H:%M (%d.%m.%Y)')}",
                ]
                if duration_line:
                    msg_lines.append(duration_line)
                if status.voltage_v is not None:
                    msg_lines.append(f"⚡ Напруга: <b>{status.voltage_v:.1f} В</b>")
                msg_lines.append(context_line)
            else:
                msg_lines = [
                    "🔴 <b>Світло ЗНИКЛО вдома!</b>",
                    f"🕐 {now_kyiv.strftime('%H:%M (%d.%m.%Y)')}",
                ]
                if duration_line:
                    msg_lines.append(duration_line)
                msg_lines.append(context_line)

            notifier.send_message("\n".join(msg_lines))

    return status


def _process_schedule_updates(
    config: BotConfig,
    state: dict[str, Any],
    snapshot: ScheduleSnapshot | None,
    notifier: TelegramNotifier,
    now_kyiv: datetime,
    suppress_alerts: bool,
) -> None:
    """Detect schedule changes, new tomorrow schedule, and emergency attention notices."""
    if snapshot is None:
        return

    today = now_kyiv.date()
    tomorrow = today + timedelta(days=1)
    saved_schedules: dict[str, Any] = state.setdefault("schedules", {})

    for target_day in (today, tomorrow):
        day_sched = snapshot.days.get(target_day)
        if day_sched is None:
            continue

        day_key = day_sched.date_str
        new_sig = day_sched.to_signature()
        old_sig = saved_schedules.get(day_key)

        if old_sig is None:
            saved_schedules[day_key] = new_sig
            if not suppress_alerts:
                if target_day == tomorrow:
                    header = f"📅 <b>З'явився графік на завтра ({day_sched.date_ua})</b>"
                else:
                    header = f"📅 <b>Опубліковано графік на сьогодні ({day_sched.date_ua})</b>"
                msg = (
                    f"{header}\n"
                    f"📍 {html.escape(config.city_name)} • Черга <b>{html.escape(config.queue_id)}</b>\n\n"
                    f"{format_day_schedule_lines(day_sched)}"
                )
                notifier.send_message(msg)
        elif old_sig != new_sig:
            saved_schedules[day_key] = new_sig
            if not suppress_alerts:
                day_label = "сьогодні" if target_day == today else "завтра"
                msg = (
                    f"⚠️ <b>ЗМІНИВСЯ графік на {day_label} ({day_sched.date_ua})!</b>\n"
                    f"📍 {html.escape(config.city_name)} • Черга <b>{html.escape(config.queue_id)}</b>\n\n"
                    f"{format_day_schedule_lines(day_sched)}"
                )
                notifier.send_message(msg)

    # Check emergency / special operator attention banner
    if snapshot.attention and snapshot.attention != state.get("last_attention"):
        state["last_attention"] = snapshot.attention
        if not suppress_alerts:
            notifier.send_message(
                f"🚨 <b>Повідомлення від Чернігівобленерго:</b>\n{html.escape(snapshot.attention)}"
            )
    elif snapshot.attention is None and state.get("last_attention") is not None:
        state["last_attention"] = None


def _process_reminders(
    config: BotConfig,
    state: dict[str, Any],
    snapshot: ScheduleSnapshot | None,
    notifier: TelegramNotifier,
    now_kyiv: datetime,
    suppress_alerts: bool,
) -> None:
    """Send 15-30 min advance warnings before scheduled outage start and power return."""
    if snapshot is None:
        return

    sent_set = set(state.get("sent_reminders") or [])
    outages = build_continuous_outages(snapshot.days)
    remind_window = config.remind_minutes

    for period in outages:
        # 1. Reminder before outage starts
        mins_to_start = (period.start_dt - now_kyiv).total_seconds() / 60.0
        if 0 < mins_to_start <= remind_window:
            event_key = f"{period.start_dt.strftime('%Y-%m-%d')}|outage_start|{period.start_dt.strftime('%H:%M')}"
            if event_key not in sent_set:
                sent_set.add(event_key)
                if not suppress_alerts:
                    end_str = (
                        "24:00+"
                        if period.continues_after_data
                        else (
                            "24:00"
                            if (period.end_dt.hour == 0 and period.end_dt.minute == 0 and period.end_dt.date() == period.start_dt.date() + timedelta(days=1))
                            else period.end_dt.strftime("%H:%M")
                        )
                    )
                    dur_min = int((period.end_dt - period.start_dt).total_seconds() // 60)
                    mins_rounded = max(1, int(round(mins_to_start)))
                    msg = (
                        f"⏳ <b>Через ~{mins_rounded} хв планове відключення світла!</b>\n"
                        f"📍 {html.escape(config.city_name)} • Черга <b>{html.escape(config.queue_id)}</b>\n"
                        f"🔴 Період: <b>{period.start_dt.strftime('%H:%M')} – {end_str}</b> ({format_duration_ua(dur_min)})\n"
                        "🔋 Перевірте заряд пристроїв та павербанків."
                    )
                    notifier.send_message(msg)

        # 2. Reminder before power returns (skip if outage continues past available schedule data)
        if not period.continues_after_data:
            mins_to_end = (period.end_dt - now_kyiv).total_seconds() / 60.0
            if 0 < mins_to_end <= remind_window:
                event_key = f"{period.end_dt.strftime('%Y-%m-%d')}|power_return|{period.end_dt.strftime('%H:%M')}"
                if event_key not in sent_set:
                    sent_set.add(event_key)
                    if not suppress_alerts:
                        mins_rounded = max(1, int(round(mins_to_end)))
                        msg = (
                            f"💡 <b>Через ~{mins_rounded} хв (о {period.end_dt.strftime('%H:%M')}) за графіком має повернутися світло!</b>\n"
                            f"📍 {html.escape(config.city_name)} • Черга <b>{html.escape(config.queue_id)}</b>"
                        )
                        notifier.send_message(msg)

    state["sent_reminders"] = sorted(sent_set)


def _process_morning_summary(
    config: BotConfig,
    state: dict[str, Any],
    snapshot: ScheduleSnapshot | None,
    plug_live: PlugStatus | None,
    notifier: TelegramNotifier,
    now_kyiv: datetime,
    force_summary: bool,
) -> None:
    """Send daily morning summary once per day at or after `morning_summary_hour`."""
    today_str = now_kyiv.date().isoformat()

    if force_summary:
        msg = build_status_message(
            config=config,
            snapshot=snapshot,
            plug_state=state["plug"],
            plug_live=plug_live,
            now_kyiv=now_kyiv,
            title="☀️ Зведення по світлу",
        )
        notifier.send_message(msg)
        return

    if state.get("last_morning_summary_date") == today_str:
        return

    # Send between morning_summary_hour (default 07:00) and 11:59 Kyiv time
    if config.morning_summary_hour <= now_kyiv.hour < 12:
        msg = build_status_message(
            config=config,
            snapshot=snapshot,
            plug_state=state["plug"],
            plug_live=plug_live,
            now_kyiv=now_kyiv,
            title="☀️ Доброго ранку! Графік на сьогодні",
        )
        if notifier.send_message(msg):
            state["last_morning_summary_date"] = today_str


def _process_telegram_commands(
    config: BotConfig,
    state: dict[str, Any],
    snapshot: ScheduleSnapshot | None,
    plug_live: PlugStatus | None,
    notifier: TelegramNotifier,
    now_kyiv: datetime,
) -> None:
    """Respond to optional user commands (/status, /schedule, /help) from the owner chat."""
    commands, next_offset = notifier.poll_commands(state.get("telegram_update_offset"))
    if next_offset != state.get("telegram_update_offset"):
        state["telegram_update_offset"] = next_offset

    if not commands:
        return

    # Deduplicate identical actions sent within the same polling window
    handled: set[str] = set()
    for cmd_obj in commands:
        cmd = cmd_obj.command
        if cmd in ("/start", "/status"):
            action = "status"
        elif cmd in ("/schedule", "/grafik"):
            action = "schedule"
        elif cmd == "/help":
            action = "help"
        else:
            continue

        if action in handled:
            continue
        handled.add(action)

        if action == "status":
            notifier.send_message(
                build_status_message(
                    config=config,
                    snapshot=snapshot,
                    plug_state=state["plug"],
                    plug_live=plug_live,
                    now_kyiv=now_kyiv,
                )
            )
        elif action == "schedule":
            notifier.send_message(build_schedule_only_message(config, snapshot, now_kyiv))
        elif action == "help":
            notifier.send_message(
                "<b>🤖 Команди бота світла</b>\n\n"
                "/status — реальний статус розетки вдома + графік\n"
                "/schedule — графік відключень (черга "
                f"{html.escape(config.queue_id)})\n"
                "/help — список команд\n\n"
                "<i>Бот перевіряє оновлення кожні ~5 хвилин через GitHub Actions.</i>"
            )


def run_cycle(
    config: BotConfig,
    now_kyiv: datetime | None = None,
    snapshot: ScheduleSnapshot | None = None,
    fetch_schedule: bool = True,
    plug_client: TuyaCloudClient | None = None,
    notifier: TelegramNotifier | None = None,
    force_summary: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute one monitoring cycle and persist state if changed."""
    now = (now_kyiv or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    state = load_state(config.state_path)
    is_first_run = not bool(state.get("initialized"))

    tg = notifier or TelegramNotifier(
        bot_token=config.telegram_bot_token,
        chat_id=config.telegram_chat_id,
        dry_run=dry_run,
    )

    if snapshot is None and fetch_schedule:
        try:
            snapshot = fetch_latest_schedule(queue_id=config.queue_id)
        except Exception as exc:
            logger.error("Failed to fetch Chernihivoblenergo schedule: %s", exc)
            snapshot = None

    if plug_client is None and config.tuya_configured:
        plug_client = TuyaCloudClient(
            access_id=config.tuya_access_id,
            access_secret=config.tuya_access_secret,
            region=config.tuya_region,
        )

    # 1. Smart Life real-time plug check
    plug_live = _process_plug_check(
        config=config,
        state=state,
        snapshot=snapshot,
        plug_client=plug_client,
        notifier=tg,
        now_kyiv=now,
        suppress_alerts=is_first_run,
    )

    # 2. Schedule updates & tomorrow appearance
    _process_schedule_updates(
        config=config,
        state=state,
        snapshot=snapshot,
        notifier=tg,
        now_kyiv=now,
        suppress_alerts=is_first_run,
    )

    # 3. Pre-outage & pre-return reminders (15-30 min advance)
    _process_reminders(
        config=config,
        state=state,
        snapshot=snapshot,
        notifier=tg,
        now_kyiv=now,
        suppress_alerts=is_first_run,
    )

    # 4. First-run welcome OR daily morning summary / forced summary
    if is_first_run:
        state["initialized"] = True
        if now.hour >= config.morning_summary_hour:
            state["last_morning_summary_date"] = now.date().isoformat()
        tg.send_message(
            build_status_message(
                config=config,
                snapshot=snapshot,
                plug_state=state["plug"],
                plug_live=plug_live,
                now_kyiv=now,
                title="✅ Бот моніторингу світла запущено!",
            )
        )
    else:
        _process_morning_summary(
            config=config,
            state=state,
            snapshot=snapshot,
            plug_live=plug_live,
            notifier=tg,
            now_kyiv=now,
            force_summary=force_summary,
        )

    # 5. Optional owner commands (/status, /schedule, /help)
    _process_telegram_commands(
        config=config,
        state=state,
        snapshot=snapshot,
        plug_live=plug_live,
        notifier=tg,
        now_kyiv=now,
    )

    prune_state(state, today=now.date())
    if not dry_run:
        changed = save_state(state, config.state_path)
        logger.info("Cycle complete (state_changed=%s)", changed)
    else:
        logger.info("Dry-run cycle complete (state not saved)")

    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Chernihivoblenergo 6.2 & Smart Life power monitor bot")
    parser.add_argument(
        "--force-summary",
        action="store_true",
        help="Send a full status & schedule summary immediately",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print Telegram messages to logs without sending or saving state",
    )
    args = parser.parse_args(argv)

    config = BotConfig.from_env()
    run_cycle(
        config=config,
        force_summary=args.force_summary,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

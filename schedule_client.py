"""Chernihivoblenergo (Чернігівобленерго) outage schedule fetcher and parser.

Fetches live JSON schedules from two independent auto-updated public mirrors
(`uapowerguardkit/outage-data-ua` and `yaroslav2901/OE_OUTAGE_DATA`), selects
the freshest dataset by `lastUpdated`, and parses half-hour slots for the
configured queue (default: `6.2` -> `GPV6.2`).
"""

from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

KYIV_TZ = ZoneInfo("Europe/Kyiv")

DEFAULT_SOURCES: tuple[tuple[str, str], ...] = (
    (
        "outage-data-ua",
        "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/chernihiv.json",
    ),
    (
        "OE_OUTAGE_DATA",
        "https://raw.githubusercontent.com/yaroslav2901/OE_OUTAGE_DATA/main/data/Chernihivoblenergo.json",
    ),
)

# Maps raw hour codes from Chernihivoblenergo JSON to two 30-minute half-hour slots.
# Values: "on", "off", "maybe"
HOUR_CODE_TO_SLOTS: dict[str, tuple[str, str]] = {
    "yes": ("on", "on"),
    "no": ("off", "off"),
    "first": ("off", "on"),
    "second": ("on", "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", "on"),
    "msecond": ("on", "maybe"),
}


@dataclass(frozen=True)
class TimeInterval:
    """Half-hour aligned outage interval within a single Kyiv calendar day."""

    start_slot: int  # 0..47 (each slot = 30 min)
    end_slot: int    # 1..48

    @property
    def start_str(self) -> str:
        return slot_to_hhmm(self.start_slot)

    @property
    def end_str(self) -> str:
        return slot_to_hhmm(self.end_slot)

    @property
    def duration_minutes(self) -> int:
        return (self.end_slot - self.start_slot) * 30

    def to_pair(self) -> list[str]:
        return [self.start_str, self.end_str]

    def format_range(self) -> str:
        return f"{self.start_str} – {self.end_str}"


@dataclass(frozen=True)
class DaySchedule:
    """Parsed schedule for one calendar date (Kyiv time) for a specific queue."""

    day: date
    queue_label: str
    off_intervals: tuple[TimeInterval, ...]
    maybe_intervals: tuple[TimeInterval, ...]

    @property
    def date_str(self) -> str:
        return self.day.isoformat()

    @property
    def date_ua(self) -> str:
        return self.day.strftime("%d.%m.%Y")

    @property
    def total_off_minutes(self) -> int:
        return sum(iv.duration_minutes for iv in self.off_intervals)

    @property
    def total_maybe_minutes(self) -> int:
        return sum(iv.duration_minutes for iv in self.maybe_intervals)

    def to_signature(self) -> dict[str, list[list[str]]]:
        """Stable JSON-serializable representation used for change detection."""
        return {
            "off": [iv.to_pair() for iv in self.off_intervals],
            "maybe": [iv.to_pair() for iv in self.maybe_intervals],
        }


@dataclass(frozen=True)
class ScheduleSnapshot:
    """Complete fetched schedule snapshot across available days."""

    source_name: str
    last_updated_iso: str
    fact_update_label: str
    queue_id: str
    days: dict[date, DaySchedule]
    attention: str | None = None


@dataclass(frozen=True)
class ContinuousOutage:
    """A continuous outage period that may span across midnight."""

    start_dt: datetime
    end_dt: datetime
    continues_after_data: bool = False


def slot_to_hhmm(slot: int) -> str:
    """Convert half-hour slot index (0..48) to HH:MM string (48 -> '24:00')."""
    if slot == 48:
        return "24:00"
    hours, rem = divmod(slot, 2)
    return f"{hours:02d}:{rem * 30:02d}"


def slot_to_datetime(day: date, slot: int) -> datetime:
    """Convert a Kyiv calendar date + half-hour slot (0..48) to timezone-aware datetime."""
    if slot == 48:
        next_day = day + timedelta(days=1)
        return datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=KYIV_TZ)
    hours, rem = divmod(slot, 2)
    return datetime(day.year, day.month, day.day, hours, rem * 30, tzinfo=KYIV_TZ)


def format_duration_ua(minutes: int) -> str:
    """Format a duration in minutes into concise Ukrainian text (e.g. '3 год 30 хв')."""
    minutes = max(0, int(round(minutes)))
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} год {mins} хв"
    if hours:
        return f"{hours} год"
    return f"{mins} хв"


def normalize_queue_key(queue_id: str) -> str:
    """Normalize queue identifier ('6.2' or 'GPV6.2') into JSON key ('GPV6.2')."""
    cleaned = queue_id.strip().upper()
    if cleaned.startswith("GPV"):
        return cleaned
    return f"GPV{cleaned}"


def _extract_intervals(slots: list[str], target_state: str) -> tuple[TimeInterval, ...]:
    """Merge consecutive 30-minute slots matching `target_state` into intervals."""
    intervals: list[TimeInterval] = []
    start: int | None = None
    for idx, state in enumerate(slots):
        if state == target_state and start is None:
            start = idx
        elif state != target_state and start is not None:
            intervals.append(TimeInterval(start, idx))
            start = None
    if start is not None:
        intervals.append(TimeInterval(start, len(slots)))
    return tuple(intervals)


def parse_queue_hours(day: date, queue_label: str, hours_map: dict[str, str]) -> DaySchedule:
    """Parse 24-hour map (`'1'`..`'24'`) for one queue into half-hour intervals."""
    slots: list[str] = []
    for hour_idx in range(1, 25):
        raw_code = str(hours_map.get(str(hour_idx), "yes")).strip().lower()
        first_half, second_half = HOUR_CODE_TO_SLOTS.get(raw_code, ("on", "on"))
        slots.append(first_half)
        slots.append(second_half)
    return DaySchedule(
        day=day,
        queue_label=queue_label,
        off_intervals=_extract_intervals(slots, "off"),
        maybe_intervals=_extract_intervals(slots, "maybe"),
    )


def _parse_iso_dt(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=ZoneInfo("UTC"))
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=ZoneInfo("UTC"))


def parse_schedule_payload(
    payload: dict[str, Any],
    source_name: str,
    queue_id: str = "6.2",
) -> ScheduleSnapshot:
    """Parse a raw Chernihivoblenergo JSON payload into a `ScheduleSnapshot`."""
    queue_key = normalize_queue_key(queue_id)
    clean_label = queue_key.removeprefix("GPV")
    fact = payload.get("fact") or {}
    raw_days = fact.get("data") or {}
    if not isinstance(raw_days, dict) or not raw_days:
        raise ValueError(f"No schedule day data in payload from {source_name}")

    parsed_days: dict[date, DaySchedule] = {}
    for ts_key, queues in raw_days.items():
        if not isinstance(queues, dict):
            continue
        hours_map = queues.get(queue_key)
        if not isinstance(hours_map, dict):
            continue
        try:
            day_date = datetime.fromtimestamp(int(ts_key), KYIV_TZ).date()
        except (ValueError, TypeError):
            continue
        parsed_days[day_date] = parse_queue_hours(day_date, clean_label, hours_map)

    if not parsed_days:
        raise ValueError(f"Queue {queue_key} not found in payload from {source_name}")

    raw_attention = payload.get("attention")
    attention = raw_attention.strip() if isinstance(raw_attention, str) and raw_attention.strip() else None

    return ScheduleSnapshot(
        source_name=source_name,
        last_updated_iso=str(payload.get("lastUpdated") or ""),
        fact_update_label=str(fact.get("update") or ""),
        queue_id=clean_label,
        days=parsed_days,
        attention=attention,
    )


def fetch_latest_schedule(
    queue_id: str = "6.2",
    sources: tuple[tuple[str, str], ...] = DEFAULT_SOURCES,
    timeout: int = 15,
) -> ScheduleSnapshot:
    """Fetch from all configured mirrors and return the freshest valid snapshot."""
    snapshots: list[ScheduleSnapshot] = []
    errors: list[str] = []

    for source_name, url in sources:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "svitlo-pryluky-bot/1.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            snapshot = parse_schedule_payload(payload, source_name=source_name, queue_id=queue_id)
            snapshots.append(snapshot)
            logger.info(
                "Fetched schedule from %s (lastUpdated=%s, days=%s)",
                source_name,
                snapshot.last_updated_iso,
                [d.isoformat() for d in sorted(snapshot.days)],
            )
        except Exception as exc:
            logger.warning("Failed to fetch schedule from %s: %s", source_name, exc)
            errors.append(f"{source_name}: {exc}")

    if not snapshots:
        raise RuntimeError(f"All schedule sources failed: {'; '.join(errors)}")

    # Pick the snapshot covering the newest dates and freshest lastUpdated timestamp.
    snapshots.sort(
        key=lambda s: (max(s.days.keys()), _parse_iso_dt(s.last_updated_iso)),
        reverse=True,
    )
    best = snapshots[0]

    # Preserve non-empty attention message if a secondary source has one and primary omitted it.
    if best.attention is None:
        for alt in snapshots[1:]:
            if alt.attention:
                best = ScheduleSnapshot(
                    source_name=best.source_name,
                    last_updated_iso=best.last_updated_iso,
                    fact_update_label=best.fact_update_label,
                    queue_id=best.queue_id,
                    days=best.days,
                    attention=alt.attention,
                )
                break

    return best


def build_continuous_outages(days: dict[date, DaySchedule]) -> list[ContinuousOutage]:
    """Build merged continuous outage periods across consecutive available days."""
    if not days:
        return []

    raw_periods: list[ContinuousOutage] = []
    sorted_dates = sorted(days.keys())
    max_date = sorted_dates[-1]

    for day in sorted_dates:
        sched = days[day]
        for iv in sched.off_intervals:
            start_dt = slot_to_datetime(day, iv.start_slot)
            end_dt = slot_to_datetime(day, iv.end_slot)
            continues = (day == max_date and iv.end_slot == 48)
            raw_periods.append(
                ContinuousOutage(
                    start_dt=start_dt,
                    end_dt=end_dt,
                    continues_after_data=continues,
                )
            )

    if not raw_periods:
        return []

    merged: list[ContinuousOutage] = [raw_periods[0]]
    for current in raw_periods[1:]:
        prev = merged[-1]
        if prev.end_dt == current.start_dt:
            merged[-1] = ContinuousOutage(
                start_dt=prev.start_dt,
                end_dt=current.end_dt,
                continues_after_data=current.continues_after_data,
            )
        else:
            merged.append(current)
    return merged


def format_day_schedule_lines(day_sched: DaySchedule) -> str:
    """Format a single day's outage schedule for Telegram HTML messages."""
    lines: list[str] = []
    if not day_sched.off_intervals and not day_sched.maybe_intervals:
        lines.append("✅ Відключень не заплановано")
        return "\n".join(lines)

    for iv in day_sched.off_intervals:
        lines.append(f"🔴 <b>{iv.format_range()}</b> ({format_duration_ua(iv.duration_minutes)})")

    for iv in day_sched.maybe_intervals:
        lines.append(f"🟡 <b>{iv.format_range()}</b> (можливе, {format_duration_ua(iv.duration_minutes)})")

    if day_sched.total_off_minutes > 0:
        lines.append(f"📊 Разом без світла: <b>{format_duration_ua(day_sched.total_off_minutes)}</b>")

    return "\n".join(lines)


def describe_schedule_context(
    snapshot: ScheduleSnapshot | None,
    now_kyiv: datetime,
    is_power_on: bool,
    grace_minutes: int = 20,
) -> str:
    """Return a concise Ukrainian line cross-referencing actual power state with schedule."""
    if snapshot is None:
        return "📋 Графік тимчасово недоступний"

    outages = build_continuous_outages(snapshot.days)
    grace = timedelta(minutes=grace_minutes)

    if not is_power_on:
        # Check if we are currently inside (or within grace window of) a scheduled outage
        for period in outages:
            if (period.start_dt - grace) <= now_kyiv <= (period.end_dt + grace):
                end_label = _format_dt_relative(period.end_dt, now_kyiv)
                if period.continues_after_data:
                    return (
                        f"📋 За графіком (черга {snapshot.queue_id}): "
                        f"відключення з {period.start_dt.strftime('%H:%M')} (триває після 24:00)"
                    )
                return (
                    f"📋 За графіком (черга {snapshot.queue_id}): "
                    f"{period.start_dt.strftime('%H:%M')} – {period.end_dt.strftime('%H:%M')} "
                    f"(очікуємо повернення {end_label})"
                )
        return f"⚠️ Поза графіком черги {snapshot.queue_id} (можливо, екстрене або аварійне відключення)"

    # Power is ON: find next scheduled outage
    for period in outages:
        if period.start_dt > now_kyiv:
            delta_min = int((period.start_dt - now_kyiv).total_seconds() // 60)
            start_label = _format_dt_relative(period.start_dt, now_kyiv)
            end_str = "24:00" if (period.end_dt.hour == 0 and period.end_dt.minute == 0) else period.end_dt.strftime("%H:%M")
            return (
                f"📋 Наступне за графіком (черга {snapshot.queue_id}): "
                f"{start_label} – {end_str} (через {format_duration_ua(delta_min)})"
            )

    return f"📋 Найближчих відключень за графіком (черга {snapshot.queue_id}) поки немає"


def _format_dt_relative(target_dt: datetime, now_kyiv: datetime) -> str:
    time_str = "24:00" if (
        target_dt.hour == 0
        and target_dt.minute == 0
        and target_dt.date() == now_kyiv.date() + timedelta(days=1)
    ) else target_dt.strftime("%H:%M")

    if target_dt.date() == now_kyiv.date() or time_str == "24:00":
        return f"о {time_str}"
    if target_dt.date() == now_kyiv.date() + timedelta(days=1):
        return f"завтра о {target_dt.strftime('%H:%M')}"
    return f"{target_dt.strftime('%d.%m о %H:%M')}"

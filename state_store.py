"""Persistent JSON state storage for GitHub Actions runs."""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_STATE_PATH = Path("state/bot_state.json")


def default_state() -> dict[str, Any]:
    return {
        "initialized": False,
        "schedules": {},
        "last_attention": None,
        "last_morning_summary_date": None,
        "sent_reminders": [],
        "telegram_update_offset": None,
        "plug": {
            "online": None,
            "changed_at": None,
            "device_name": None,
            "last_voltage_v": None,
            "error_streak": 0,
            "error_alerted": False,
        },
    }


def load_state(path: Path = DEFAULT_STATE_PATH) -> dict[str, Any]:
    """Load persisted bot state, merging missing keys from defaults."""
    state = default_state()
    if not path.exists():
        return state

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key, value in raw.items():
                if key == "plug" and isinstance(value, dict):
                    state["plug"].update(value)
                else:
                    state[key] = value
    except Exception as exc:
        logger.warning("Could not parse state file %s (%s); starting fresh.", path, exc)
    return state


def prune_state(state: dict[str, Any], today: date) -> None:
    """Keep state file compact by removing schedule/reminder entries older than 3 days."""
    cutoff = (today - timedelta(days=3)).isoformat()

    schedules = state.get("schedules")
    if isinstance(schedules, dict):
        state["schedules"] = {
            day_str: sig
            for day_str, sig in schedules.items()
            if day_str >= cutoff
        }

    reminders = state.get("sent_reminders")
    if isinstance(reminders, list):
        state["sent_reminders"] = sorted(
            {
                key
                for key in reminders
                if isinstance(key, str) and key[:10] >= cutoff
            }
        )


def save_state(state: dict[str, Any], path: Path = DEFAULT_STATE_PATH) -> bool:
    """Write state atomically only if content changed. Returns True if file changed."""
    serialized = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == serialized:
                return False
        except OSError:
            pass

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    tmp_path.replace(path)
    return True

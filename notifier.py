"""Telegram Bot API client for sending alerts and handling optional commands."""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IncomingCommand:
    """A Telegram command sent by the authorized chat."""

    update_id: int
    chat_id: str
    command: str


class TelegramNotifier:
    """Zero-dependency Telegram Bot API wrapper with HTML formatting and retries."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        dry_run: bool = False,
        timeout: int = 15,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.dry_run = dry_run
        self.timeout = timeout
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send_message(self, text: str, disable_notification: bool = False) -> bool:
        """Send an HTML-formatted message to the configured Telegram chat."""
        if self.dry_run:
            logger.info("[DRY-RUN Telegram]\n%s\n%s", "-" * 40, text)
            return True

        if not self.configured:
            logger.warning("Telegram credentials missing; skipping message.")
            return False

        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        }
        encoded = json.dumps(payload).encode("utf-8")

        last_err: Exception | None = None
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(
                    f"{self.base_url}/sendMessage",
                    data=encoded,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return True
                last_err = RuntimeError(f"Telegram API error: {body}")
            except Exception as exc:
                last_err = exc
                logger.warning("Telegram send attempt %d failed: %s", attempt, exc)
                if attempt < 3:
                    time.sleep(attempt * 2)

        logger.error("Failed to send Telegram message after 3 attempts: %s", last_err)
        return False

    def poll_commands(self, offset: int | None = None) -> tuple[list[IncomingCommand], int | None]:
        """Non-blocking poll of pending Telegram commands from the authorized chat."""
        if self.dry_run or not self.configured:
            return [], offset

        query_params: dict[str, str] = {
            "timeout": "0",
            "allowed_updates": json.dumps(["message"]),
        }
        if offset is not None:
            query_params["offset"] = str(offset)

        url = f"{self.base_url}/getUpdates?{urllib.parse.urlencode(query_params)}"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                return [], offset
        except Exception as exc:
            logger.warning("Telegram getUpdates failed: %s", exc)
            return [], offset

        commands: list[IncomingCommand] = []
        next_offset = offset
        for upd in data.get("result") or []:
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int):
                next_offset = max(next_offset or 0, upd_id + 1)

            msg = upd.get("message") or {}
            msg_chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
            if msg_chat_id != self.chat_id:
                continue

            raw_text = (msg.get("text") or "").strip()
            if not raw_text.startswith("/"):
                continue

            cmd = raw_text.split()[0].split("@")[0].lower()
            commands.append(IncomingCommand(update_id=int(upd_id), chat_id=msg_chat_id, command=cmd))

        return commands, next_offset

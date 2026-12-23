"""Pure-Python Tuya Cloud OpenAPI client for Smart Life smart plugs.

Checks whether the configured Smart Life smart plug is online in Tuya Cloud
(and extracts optional voltage / power telemetry if the plug supports energy
monitoring). Uses Tuya's HMAC-SHA256 v2 request signature algorithm with zero
third-party SDK dependencies beyond `requests`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

REGION_HOSTS: dict[str, str] = {
    "eu": "https://openapi.tuyaeu.com",
    "we": "https://openapi-weaz.tuyaeu.com",
    "us": "https://openapi.tuyaus.com",
    "ue": "https://openapi-ueaz.tuyaus.com",
    "cn": "https://openapi.tuyacn.com",
    "in": "https://openapi.tuyain.com",
}


class TuyaApiError(RuntimeError):
    """Raised when Tuya Cloud cannot be queried reliably (never treated as power off)."""


@dataclass(frozen=True)
class PlugStatus:
    """Snapshot of a Smart Life plug's cloud connectivity and telemetry."""

    device_id: str
    device_name: str
    online: bool
    voltage_v: float | None = None
    power_w: float | None = None
    switch_on: bool | None = None


def compute_tuya_signature(
    access_id: str,
    access_secret: str,
    method: str,
    path_with_query: str,
    timestamp_ms: str,
    access_token: str = "",
    body: str = "",
) -> str:
    """Compute Tuya OpenAPI v2 HMAC-SHA256 signature (uppercase hex)."""
    content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else EMPTY_SHA256
    string_to_sign = f"{method.upper()}\n{content_hash}\n\n{path_with_query}"
    payload = f"{access_id}{access_token}{timestamp_ms}{string_to_sign}"
    return hmac.new(
        access_secret.encode("utf-8"),
        msg=payload.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest().upper()


def _parse_telemetry(status_list: Any) -> tuple[float | None, float | None, bool | None]:
    """Extract optional voltage (V), power (W), and relay switch state from Tuya DPs."""
    if not isinstance(status_list, list):
        return None, None, None

    voltage_v: float | None = None
    power_w: float | None = None
    switch_on: bool | None = None

    for item in status_list:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "")
        val = item.get("value")
        if code == "cur_voltage" and isinstance(val, (int, float)):
            # Tuya plugs report cur_voltage in 0.1 V units (e.g. 2245 -> 224.5 V)
            voltage_v = round(val / 10.0, 1) if val > 500 else round(float(val), 1)
        elif code == "cur_power" and isinstance(val, (int, float)):
            # Tuya plugs typically report cur_power in 0.1 W units
            power_w = round(val / 10.0, 1)
        elif code in ("switch_1", "switch") and isinstance(val, bool):
            switch_on = val

    return voltage_v, power_w, switch_on


class TuyaCloudClient:
    """Minimal, resilient client for Tuya / Smart Life Cloud OpenAPI."""

    def __init__(
        self,
        access_id: str,
        access_secret: str,
        region: str = "eu",
        timeout: int = 15,
    ) -> None:
        self.access_id = access_id.strip()
        self.access_secret = access_secret.strip()
        region_key = region.strip().lower() or "eu"
        if region_key.startswith("https://"):
            self.base_url = region_key.rstrip("/")
        else:
            self.base_url = REGION_HOSTS.get(region_key, REGION_HOSTS["eu"])
        self.timeout = timeout
        self._access_token: str | None = None

    def _request(self, method: str, path_with_query: str, use_token: bool = True) -> dict[str, Any]:
        token = self._access_token if use_token else ""
        if use_token and not token:
            token = self._fetch_token()

        timestamp_ms = str(int(time.time() * 1000))
        sign = compute_tuya_signature(
            access_id=self.access_id,
            access_secret=self.access_secret,
            method=method,
            path_with_query=path_with_query,
            timestamp_ms=timestamp_ms,
            access_token=token or "",
        )
        headers = {
            "client_id": self.access_id,
            "sign": sign,
            "t": timestamp_ms,
            "sign_method": "HMAC-SHA256",
        }
        if use_token and token:
            headers["access_token"] = token

        url = f"{self.base_url}{path_with_query}"
        try:
            req = urllib.request.Request(url, headers=headers, method=method.upper())
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise TuyaApiError(f"HTTP error calling Tuya {path_with_query}: {exc}") from exc

        if not isinstance(data, dict):
            raise TuyaApiError(f"Unexpected Tuya response type: {type(data).__name__}")

        if not data.get("success"):
            code = data.get("code")
            msg = data.get("msg", "unknown error")
            raise TuyaApiError(f"Tuya API error {code}: {msg}")

        return data

    def _fetch_token(self) -> str:
        data = self._request("GET", "/v1.0/token?grant_type=1", use_token=False)
        result = data.get("result") or {}
        token = result.get("access_token")
        if not token:
            raise TuyaApiError("Tuya token response missing access_token")
        self._access_token = str(token)
        return self._access_token

    def get_plug_status(self, device_id: str) -> PlugStatus:
        """Query Tuya Cloud for device online status (v1.0 with v2.0 fallback)."""
        dev_id = device_id.strip()
        try:
            data = self._request("GET", f"/v1.0/devices/{dev_id}", use_token=True)
            result = data.get("result") or {}
            if "online" in result:
                voltage_v, power_w, switch_on = _parse_telemetry(result.get("status"))
                return PlugStatus(
                    device_id=dev_id,
                    device_name=str(result.get("name") or "Смарт-розетка"),
                    online=bool(result["online"]),
                    voltage_v=voltage_v,
                    power_w=power_w,
                    switch_on=switch_on,
                )
        except TuyaApiError as v1_err:
            logger.warning("Tuya v1.0 device query failed (%s); trying v2.0 fallback", v1_err)
            try:
                data_v2 = self._request("GET", f"/v2.0/cloud/thing/{dev_id}", use_token=True)
                result_v2 = data_v2.get("result") or {}
                if "is_online" in result_v2 or "online" in result_v2:
                    online_val = result_v2.get("is_online", result_v2.get("online"))
                    return PlugStatus(
                        device_id=dev_id,
                        device_name=str(result_v2.get("custom_name") or result_v2.get("name") or "Смарт-розетка"),
                        online=bool(online_val),
                    )
            except TuyaApiError:
                pass
            raise v1_err

        raise TuyaApiError(f"Tuya device response for {dev_id} did not contain online status")

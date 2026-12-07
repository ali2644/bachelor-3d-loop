"""HTTP control of the calibrated PWM gripper on the QS Raspberry Pi."""
from __future__ import annotations

import os
import logging
from contextlib import contextmanager
from typing import Iterator

import requests

LOGGER = logging.getLogger(__name__)


class GripperClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or os.getenv("GRIPPER_BASE_URL") or
                         os.getenv("QS_BASE_URL") or "http://10.8.170.59:8000").rstrip("/")

    def _request(self, method: str, path: str, expected: dict) -> None:
        # Never retry a motion automatically after a timeout.
        try:
            response = requests.request(method, f"{self.base_url}{path}", timeout=5)
            response.raise_for_status()
            result = response.json()
        except (requests.RequestException, ValueError) as error:
            raise RuntimeError(f"Pi gripper request failed: {error}") from error
        if not isinstance(result, dict) or any(result.get(k) != v for k, v in expected.items()):
            raise RuntimeError(f"Unexpected Pi gripper response: {result!r}")

    def health(self) -> None:
        self._request("GET", "/gripper/health", {
            "status": "ok", "service": "gripper", "supports_close_hold": True,
        })

    @contextmanager
    def hold_closed(self) -> Iterator[None]:
        """Keep close PWM active for a movement, then stop without opening."""
        try:
            self._request("POST", "/gripper/hold-close", {
                "status": "holding", "pulse_us": 1500, "pwm_active": True,
            })
            LOGGER.info("Continuous gripper close PWM active: 1500 us at 50 Hz")
            yield
        except BaseException:
            # Also stop if the start response was lost after PWM was enabled.
            try:
                self.release_hold()
            except Exception:
                LOGGER.exception("Could not stop gripper hold; PWM may still be active on the Pi.")
            raise
        else:
            self.release_hold()

    def release_hold(self) -> None:
        self._request("POST", "/gripper/release-hold", {
            "status": "completed", "pwm_active": False,
        })
        LOGGER.info("Continuous gripper close PWM stopped")

    def check_hold_active(self) -> None:
        self._request("GET", "/gripper/hold-status", {
            "status": "holding", "pulse_us": 1500, "pwm_active": True,
        })

    def open(self) -> None:
        self._move("open", 1760)

    def close(self) -> None:
        self._move("close", 1500)

    def _move(self, action: str, pulse_us: int) -> None:
        self._request("POST", f"/gripper/{action}", {
            "status": "completed", "action": action,
            "pulse_us": pulse_us, "pwm_active": False,
        })

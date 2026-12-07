"""Servo pulses and explicit close-hold phase; imports never touch GPIO."""
from __future__ import annotations

import importlib
import atexit
import logging
import threading
import time
from typing import Literal

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/gripper", tags=["gripper"])
LOGGER = logging.getLogger(__name__)
GPIO_CHIP = 0  # Verified pinctrl-rp1 on this Raspberry Pi 5.
GPIO_PIN = 18  # Physical header pin 12.
PULSE_US = {"open": 1760, "close": 1500}
SERVO_FREQUENCY_HZ = 50
PULSE_CYCLES = {"open": 25, "close": 75}
_lock = threading.Lock()
_hold = None


def _lgpio():
    return importlib.import_module("lgpio")


@router.get("/health")
def health() -> dict:
    """Check library and chip access without claiming or moving GPIO18."""
    try:
        gpio = _lgpio()
        handle = gpio.gpiochip_open(GPIO_CHIP)
        gpio.gpiochip_close(handle)
    except Exception as error:
        raise HTTPException(503, "Gripper GPIO unavailable") from error
    return {"status": "ok", "service": "gripper", "supports_close_hold": True}


def _release_gpio(gpio, handle) -> None:
    try:
        # tx_servo(..., 0) fails with the installed lgpio version.
        gpio.gpio_free(handle, GPIO_PIN)
        gpio.gpio_claim_output(handle, GPIO_PIN, 0)
        if gpio.gpio_read(handle, GPIO_PIN) != 0:
            raise RuntimeError("GPIO18 did not return LOW")
        gpio.gpio_free(handle, GPIO_PIN)
    finally:
        gpio.gpiochip_close(handle)


def _stop_hold() -> None:
    global _hold
    if _hold is not None:
        gpio, handle = _hold
        try:
            _release_gpio(gpio, handle)
        finally:
            _hold = None


def _shutdown_hold() -> None:
    with _lock:
        _stop_hold()


atexit.register(_shutdown_hold)


@router.post("/hold-close")
def hold_close() -> dict:
    global _hold
    if not _lock.acquire(blocking=False):
        raise HTTPException(409, "Gripper is busy")
    try:
        if _hold is not None:
            raise HTTPException(409, "Gripper close hold is already active")
        gpio = _lgpio()
        handle = gpio.gpiochip_open(GPIO_CHIP)
        claimed = False
        try:
            gpio.gpio_claim_output(handle, GPIO_PIN, 0)
            claimed = True
            # Zero cycles keeps sending the calibrated close pulse until stopped.
            gpio.tx_servo(handle, GPIO_PIN, PULSE_US["close"], 50, 0, 0)
            _hold = (gpio, handle)
        except Exception:
            if claimed:
                _release_gpio(gpio, handle)
            else:
                gpio.gpiochip_close(handle)
            raise
    except HTTPException:
        raise
    except Exception as error:
        LOGGER.exception("Could not start gripper close hold")
        raise HTTPException(503, "Could not start gripper close hold") from error
    finally:
        _lock.release()
    return {"status": "holding", "pulse_us": PULSE_US["close"], "pwm_active": True}


@router.post("/release-hold")
def release_hold() -> dict:
    if not _lock.acquire(blocking=False):
        raise HTTPException(409, "Gripper is busy")
    try:
        _stop_hold()
    except Exception as error:
        LOGGER.exception("Could not stop gripper close hold")
        raise HTTPException(503, "Could not stop gripper close hold; inspect hardware") from error
    finally:
        _lock.release()
    return {"status": "completed", "pwm_active": False}


@router.get("/hold-status")
def hold_status() -> dict:
    with _lock:
        active = False
        if _hold is not None:
            gpio, handle = _hold
            try:
                active = gpio.tx_busy(handle, GPIO_PIN, gpio.TX_PWM) == 1
            except Exception as error:
                raise HTTPException(503, "Could not read gripper PWM state") from error
        return {"status": "holding" if active else "inactive",
                "pulse_us": PULSE_US["close"], "pwm_active": active}


def pulse_gripper(pulse_us: int, cycles: int = 25) -> None:
    gpio = _lgpio()
    handle = gpio.gpiochip_open(GPIO_CHIP)
    claimed = False
    try:
        # An exclusive GPIO claim also prevents concurrent worker processes
        # from driving this pin. Never override an existing claim.
        gpio.gpio_claim_output(handle, GPIO_PIN, 0)
        claimed = True
        gpio.tx_servo(handle, GPIO_PIN, pulse_us, SERVO_FREQUENCY_HZ, 0, cycles)
        time.sleep(cycles / SERVO_FREQUENCY_HZ + 0.2)
    finally:
        try:
            if claimed:
                # tx_servo(..., 0) fails with the installed lgpio version.
                gpio.gpio_free(handle, GPIO_PIN)
                gpio.gpio_claim_output(handle, GPIO_PIN, 0)
                if gpio.gpio_read(handle, GPIO_PIN) != 0:
                    raise RuntimeError("GPIO18 did not return LOW")
                gpio.gpio_free(handle, GPIO_PIN)
        finally:
            gpio.gpiochip_close(handle)


@router.post("/{action}")
def move(action: Literal["open", "close"]) -> dict:
    if not _lock.acquire(blocking=False):
        raise HTTPException(409, "Gripper is busy")
    try:
        if _hold is not None:
            raise HTTPException(409, "Release the close hold before moving the gripper")
        pulse_gripper(PULSE_US[action], PULSE_CYCLES[action])
    except HTTPException:
        raise
    except Exception as error:
        LOGGER.exception("Gripper command failed")
        raise HTTPException(503, "Gripper command failed; inspect hardware before retrying") from error
    finally:
        _lock.release()
    return {"status": "completed", "action": action,
            "pulse_us": PULSE_US[action], "pwm_active": False}

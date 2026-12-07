"""Failure-score policy; models and camera capture run on the Raspberry Pi."""
from __future__ import annotations

import base64
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

import requests

LOGGER = logging.getLogger(__name__)


class FailureSource(Protocol):
    def health(self) -> None: ...
    def score(self) -> float: ...


class FailureDetectorClient:
    """Contract for the Pi integration, not an assumed upstream repo API."""

    def __init__(self, base_url: str, timeout_seconds: float = 60,
                 image_directory: Path | None = None) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Detection timeout must be finite and positive")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout_seconds
        self.archive_directory: Path | None = None
        self.image_directory = image_directory if image_directory is not None else (
            Path(__file__).resolve().parents[2] / "data" / "tmp_failure_images"
        )
        self.image_directory.mkdir(parents=True, exist_ok=True)
        # Only remove our own snapshots; never delete other project files.
        for old_image in self.image_directory.glob("failure_*.jpg"):
            old_image.unlink()

    def health(self) -> None:
        response = requests.get(f"{self.base_url}/failure/health", timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("status") != "ok":
            raise RuntimeError("Failure detector is not ready")

    def score(self) -> float:
        request_id = uuid.uuid4().hex
        response = requests.post(
            f"{self.base_url}/failure/score",
            json={"request_id": request_id, "include_image": True}, timeout=self.timeout,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("request_id") != request_id:
            raise ValueError("Failure detector returned an unrelated or stale sample")
        score = validate_score(data.get("score"))
        try:
            image = base64.b64decode(data["image_base64"], validate=True)
            if not image:
                raise ValueError("Empty failure image")
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            filename = f"failure_{timestamp}_score_{score}_{request_id}.jpg"
            (self.image_directory / filename).write_bytes(image)
            if self.archive_directory is not None:
                with (self.archive_directory / filename).open("xb") as archived:
                    archived.write(image)
        except (KeyError, ValueError, TypeError, OSError) as error:
            LOGGER.warning("Could not save failure image on main PC: %s", error)
        return score


def validate_score(value: object) -> float:
    if type(value) not in {int, float} or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("Failure score must be a finite number between 0 and 1")
    return float(value)


@dataclass(frozen=True)
class FailurePolicy:
    # Initial experiment settings, not validated production thresholds.
    threshold: float = 0.8
    consecutive_frames: int = 3
    interval_seconds: float = 5
    start_delay_seconds: float = 30
    max_errors: int = 3

    def __post_init__(self) -> None:
        validate_score(self.threshold)
        for name in ("consecutive_frames", "max_errors"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not math.isfinite(self.interval_seconds) or self.interval_seconds <= 0:
            raise ValueError("Detection interval must be finite and positive")
        if not math.isfinite(self.start_delay_seconds) or self.start_delay_seconds < 0:
            raise ValueError("Detection start delay must be finite and nonnegative")


class FailureMonitor:
    def __init__(self, source: FailureSource, policy: FailurePolicy,
                 monotonic: Callable[[], float]) -> None:
        self.source, self.policy, self.monotonic = source, policy, monotonic
        self.reset()

    def reset(self) -> None:
        self.next_sample: float | None = None
        self.high_count = 0
        self.error_count = 0

    def health(self) -> None:
        self.source.health()

    def observe(self, state: str | None) -> str | None:
        """Return an abort reason, or None. Only fresh PRINTING frames count."""
        if state != "PRINTING":
            self.high_count = 0
            return None
        now = self.monotonic()
        if self.next_sample is None:
            self.next_sample = now + self.policy.start_delay_seconds
        if now < self.next_sample:
            return None
        started = now
        try:
            score = validate_score(self.source.score())
        except Exception as error:
            self.high_count = 0
            self.error_count += 1
            LOGGER.warning("Failure detector unavailable (%s/%s): %s",
                           self.error_count, self.policy.max_errors, error)
            if self.error_count >= self.policy.max_errors:
                return "Failure monitoring unavailable after repeated capture/inference errors"
            return None
        finally:
            # No overlapping inference or backlog. Slow inference sets the cadence.
            self.next_sample = max(started + self.policy.interval_seconds, self.monotonic())
        self.error_count = 0
        self.high_count = self.high_count + 1 if score > self.policy.threshold else 0
        LOGGER.info("Failure score=%.4f threshold=%.4f consecutive=%s/%s duration=%.3fs",
                    score, self.policy.threshold, self.high_count,
                    self.policy.consecutive_frames, self.monotonic() - started)
        if self.high_count >= self.policy.consecutive_frames:
            return f"Spaghetti detected: {self.high_count} consecutive scores above {self.policy.threshold}"
        return None

"""Side-camera capture and adapter boundary for an installed failure model.

FAILURE_SCORER_FACTORY=module:function must return an object with
score(image_path: Path, roi: tuple[int,int,int,int] | None) -> float.
The supplied upstream adapter is qs.failure_scorer:create_scorer.
"""
from __future__ import annotations

import base64
import importlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/failure", tags=["failure detection"])
LOGGER = logging.getLogger(__name__)
_lock = threading.Lock()
_scorer = None


class SampleRequest(BaseModel):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    include_image: bool = False


def _camera_settings() -> tuple[Path, int, int, tuple[int, int, int, int] | None]:
    configured = os.getenv("FAILURE_CAMERA_DEVICE", "")
    if not configured:
        raise ValueError("FAILURE_CAMERA_DEVICE must explicitly identify the side camera")
    device = Path(configured)
    if not device.exists():
        raise ValueError(f"Side camera missing: {device}")
    top = Path(os.getenv("CAMERA_DEVICE_PATH", "/dev/video0"))
    if device.resolve() == top.resolve():
        raise ValueError("Side camera must not be the top camera")
    width = int(os.getenv("FAILURE_CAMERA_WIDTH", "640"))
    height = int(os.getenv("FAILURE_CAMERA_HEIGHT", "480"))
    if width <= 0 or height <= 0:
        raise ValueError("Camera resolution must be positive")
    roi_text = os.getenv("FAILURE_ROI", "").strip()
    roi = tuple(int(v) for v in roi_text.split(",")) if roi_text else None
    if roi is not None:
        if len(roi) != 4:
            raise ValueError("ROI must be x,y,width,height")
        x, y, w, h = roi
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x+w > width or y+h > height:
            raise ValueError("ROI outside configured image dimensions")
    return device, width, height, roi


def _get_scorer():
    global _scorer
    if _scorer is None:
        spec = os.getenv("FAILURE_SCORER_FACTORY", "")
        if ":" not in spec:
            raise ValueError("Failure model adapter not configured (FAILURE_SCORER_FACTORY)")
        module, factory = spec.split(":", 1)
        scorer = getattr(importlib.import_module(module), factory)()
        if not callable(getattr(scorer, "score", None)):
            raise ValueError("Failure model adapter must expose score(image_path, roi)")
        _scorer = scorer
    return _scorer


def _capture(device: Path, width: int, height: int, output: Path) -> None:
    warmup = int(os.getenv("FAILURE_CAMERA_WARMUP_FRAMES", "30"))
    if not 0 <= warmup <= 300:
        raise ValueError("Camera warmup must be between 0 and 300 frames")
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "v4l2", "-input_format", "mjpeg", "-video_size", f"{width}x{height}",
        "-i", str(device), "-vf", f"select=gte(n\\,{warmup})",
        "-frames:v", "1", "-y", str(output),
    ], check=True, capture_output=True, timeout=15)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError("Side camera produced no image")


def _sample(include_image: bool = False) -> dict:
    # Import here keeps QS API independent of the main-computer package.
    import math
    device, width, height, roi = _camera_settings()
    scorer = _get_scorer()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="failure-frame-") as directory:
        image = Path(directory) / "frame.jpg"
        _capture(device, width, height, image)
        captured = time.monotonic()
        score = scorer.score(image, roi=roi)
        if isinstance(score, bool):
            raise ValueError("Model returned a boolean instead of a score")
        score = float(score)
        if not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError("Model returned an invalid failure score")
        finished = time.monotonic()
        image_data = {}
        if include_image:
            image_data["image_base64"] = base64.b64encode(image.read_bytes()).decode("ascii")
    return {"score": score, "capture_seconds": captured-started,
            **image_data,
            "inference_seconds": finished-captured, "total_seconds": finished-started}


@router.get("/health")
def health() -> dict:
    if not _lock.acquire(blocking=False):
        raise HTTPException(409, "Failure detector busy")
    try:
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg missing")
        # A real capture + inference validates the configured model before printing.
        sample = _sample()
        return {"status": "ok", **sample}
    except Exception as error:
        raise HTTPException(503, str(error)) from error
    finally:
        _lock.release()


@router.post("/score")
def score(request: SampleRequest) -> dict:
    if not _lock.acquire(blocking=False):
        raise HTTPException(409, "Failure detector busy")
    try:
        sample = _sample(include_image=request.include_image)
        LOGGER.info("Failure sample %s: score=%s", request.request_id, sample["score"])
        return {"request_id": request.request_id, **sample}
    except Exception as error:
        LOGGER.warning("Side-camera inference failed: %s", error)
        raise HTTPException(503, str(error)) from error
    finally:
        _lock.release()

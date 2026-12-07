"""Adapter for jak4635m/fdm-failure-detector's FailureScorer API."""
from __future__ import annotations

import os
from pathlib import Path


class FdmScorer:
    def __init__(self, backend: str, model_path: Path) -> None:
        from fdm_failure_detector import FailureScorer

        if backend == "mobilevit":
            if not (model_path / "model.onnx").is_file():
                raise ValueError(f"MobileViT model missing: {model_path}")
            self.scorer = FailureScorer(backend=backend, model_dir=model_path)
        elif backend == "yolo":
            if not model_path.is_file():
                raise ValueError(f"YOLO model missing: {model_path}")
            # Only spaghetti contributes to the upstream failure score.
            self.scorer = FailureScorer(backend=backend, model_path=model_path,
                                        abort_class="spaghetti")
        else:
            raise ValueError("FAILURE_BACKEND must be mobilevit or yolo")

    def score(self, image_path: Path, roi=None) -> float:
        xyxy = None
        if roi is not None:
            x, y, width, height = roi
            xyxy = (x, y, x + width, y + height)
        return float(self.scorer.score(image_path=image_path, roi_xyxy=xyxy))


def create_scorer() -> FdmScorer:
    backend = os.getenv("FAILURE_BACKEND", "mobilevit").strip().lower()
    configured = os.getenv("FAILURE_MODEL_PATH", "")
    if not configured:
        raise ValueError("FAILURE_MODEL_PATH must identify downloaded local model files")
    return FdmScorer(backend, Path(configured).expanduser())

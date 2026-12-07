#!/usr/bin/env python3
"""Benchmark the real upstream scorer on a saved image without touching hardware."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import platform
import resource
import statistics
import time


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("mobilevit", "yolo"), required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--image", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()
    if args.runs < 2:
        parser.error("--runs must be at least 2")
    report = {"backend": args.backend, "python": platform.python_version(),
              "platform": platform.platform(), "model": str(args.model),
              "image_sha256": hashlib.sha256(args.image.read_bytes()).hexdigest()}
    try:
        started = time.perf_counter()
        from qs.failure_scorer import FdmScorer
        scorer = FdmScorer(args.backend, args.model)
        report["load_seconds"] = time.perf_counter() - started
        samples = []
        for _ in range(args.runs):
            started = time.perf_counter()
            score = scorer.score(args.image)
            elapsed = time.perf_counter() - started
            if not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError(f"Invalid score: {score}")
            samples.append({"score": score, "seconds": elapsed})
        report["samples"] = samples
        report["warm_median_seconds"] = statistics.median(x["seconds"] for x in samples[1:])
        report["peak_rss_mib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        report["status"] = "ok"
    except Exception as error:
        report["status"] = "error"
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()

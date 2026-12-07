from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import time
from push import send_push_notification
from functools import partial
from pathlib import Path
from typing import Sequence

from experiments.experiment_plan import (
    generate_experiment_plan,
    load_experiment_plan,
)
from experiments.experiment_runner import ExperimentRunner
from orchestrator import (
    CycleExecutionError,
    CycleRequest,
    CycleResult,
    PrintOrchestrator,
)
from printer.print_parameters import (
    PrintParameters,
    SlicerProfileGenerator,
)


LOGGER = logging.getLogger(__name__)
PROJECT_DIR = Path(__file__).resolve().parents[1]
EXPERIMENT_PLAN_PATH = (
    PROJECT_DIR
    / "config/experiment_plans/experiment_plan_100.csv"
)
MAX_EXPERIMENT_CYCLES = 100

########################################################################
class NtfyHandler(logging.Handler):
    def emit(self, record):
        try:
            # Drop everything below WARNING
            if record.levelno < logging.WARNING:
                return
            
            # If it's a WARNING, only proceed if it mentions a penalty value
            if record.levelno == logging.WARNING and "completed with measurement penalty" not in record.getMessage().lower():
                return

            send_push_notification(
                title=f"{record.levelname} | {record.name}",
                message=self.format(record),
                priority=5 if record.levelno >= logging.ERROR else 4,
            )

        except Exception:
            # never let notification failures break the application
            pass

########################################################################
def experiment_cycle_count(raw_value: str) -> int:
    try:
        value = int(raw_value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "experiment cycles must be an integer."
        ) from error

    if not 1 <= value <= MAX_EXPERIMENT_CYCLES:
        raise argparse.ArgumentTypeError(
            "experiment cycles must be between "
            f"1 and {MAX_EXPERIMENT_CYCLES}."
        )
    return value


def parse_arguments(
    arguments: Sequence[str] | None = None,
) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run one bounded 3D-print automation cycle or a "
            "reproducible experiment plan."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("preflight", "robot-qs", "full", "experiment"),
        default="preflight",
        help=(
            "preflight performs no robot movement; robot-qs uses an "
            "existing printed part; full also slices and prints; "
            "experiment runs entries from a CSV plan."
        ),
    )
    parser.add_argument(
        "--stl",
        type=Path,
        default=(
            PROJECT_DIR
            / "data/models/15x15_V2_rounded.stl"
        ),
    )
    parser.add_argument(
        "--profile",
        type=Path,
        default=PROJECT_DIR / "config/slicer_profile.ini",
        help=(
            "Full, working PrusaSlicer profile used as the unchanged base."
        ),
    )
    parser.add_argument(
        "--generated-profiles-dir",
        type=Path,
        default=PROJECT_DIR / "data/generated_profiles",
        help="Directory for the generated profile of each cycle.",
    )
    parser.add_argument(
        "--gcode",
        type=Path,
        default=PROJECT_DIR / "data/gcode/output.gcode",
        help=(
            "G-code output for a single cycle. In experiment mode, "
            "cycle_NNN.gcode files are written to its parent directory."
        ),
    )
    parser.add_argument(
        "--results-csv",
        type=Path,
        required=True,
        help=(
            "Explicit result file for this run or series. Use a new file "
            "name for a new series; an existing file is accepted only when "
            "its CSV schema is compatible."
        ),
    )
    parser.add_argument("--repeat", type=experiment_cycle_count, default=1,
                        help="Number of full cycles with the same parameters.")
    parser.add_argument("--start-print-number", type=experiment_cycle_count, default=1,
                        help="First archive/print number when continuing a series.")
    parser.add_argument("--failure-images-archive-dir", type=Path,
                        help="New directory for persistent failure images, numbered by print.")
    parser.add_argument(
        "--experiment-plan",
        type=Path,
        default=EXPERIMENT_PLAN_PATH,
        help="CSV file containing the 100 validated parameter sets.",
    )
    parser.add_argument(
        "--experiment-cycles",
        type=experiment_cycle_count,
        default=2,
        help=(
            "Last plan entry to run (1-100). Defaults to 2 for "
            "the first consecutive-cycle hardware test."
        ),
    )
    parser.add_argument(
        "--experiment-start-cycle",
        type=experiment_cycle_count,
        default=1,
        help=(
            "First plan entry to run (1-100). Defaults to 1. "
            "Use this together with --reuse-experiment-plan when "
            "continuing an interrupted experiment."
        ),
    )
    parser.add_argument(
        "--reuse-experiment-plan",
        action="store_true",
        help=(
            "Reuse the existing 100-entry experiment CSV instead of "
            "generating a new plan. Use this when an interrupted "
            "hardware run must keep the same parameter plan."
        ),
    )
    parser.add_argument(
        "--experiment-plan-seed",
        type=int,
        help=(
            "Optional seed for reproducible automatic experiment-plan "
            "generation."
        ),
    )
    parser.add_argument(
        "--top-solid-layers",
        type=int,
        help="Top solid layers. Defaults to the base profile.",
    )
    parser.add_argument(
        "--print-speed",
        type=float,
        help=(
            "Top solid infill speed in mm/s. "
            "Defaults to the base profile."
        ),
    )
    parser.add_argument(
        "--extrusion-width",
        type=float,
        help=(
            "Top infill extrusion width in mm. "
            "Defaults to the base profile."
        ),
    )
    parser.add_argument(
        "--extrusion-multiplier",
        type=float,
        help=(
            "Extrusion multiplier. "
            "Defaults to the base profile."
        ),
    )
    parser.add_argument(
        "--temperature",
        type=int,
        help=(
            "Print temperature in degrees Celsius. "
            "Defaults to the base profile."
        ),
    )
    parser.add_argument(
        "--fan-speed",
        type=int,
        help=(
            "Fixed part-cooling fan speed in percent (0-100). "
            "Defaults to max_fan_speed from the base profile."
        ),
    )
    parsed = parser.parse_args(arguments)
    if parsed.mode != "full" and (parsed.repeat != 1 or parsed.failure_images_archive_dir
                                  or parsed.start_print_number != 1):
        parser.error("--repeat and --failure-images-archive-dir require --mode full")
    return parsed


def required_environment(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(
            f"Required environment variable {name} is not set."
        )
    return value


def build_orchestrator(
    results_csv: Path,
) -> PrintOrchestrator:
    from printer.prusalink_service import PrusaLinkService
    from printer.slicer_service import SlicerService
    from qs.qs_api_client import QualityStationClient
    from camera.camera_client import CameraClient
    from results.csv_cycle_recorder import CsvCycleRecorder
    from robot.robot_service import RobotService
    from printer.failure_monitor import FailureDetectorClient, FailureMonitor, FailurePolicy

    printer_ip = os.getenv("PRINTER_IP", "10.8.170.57")
    robot_ip = os.getenv("ROBOT_IP", "10.8.170.41")
    api_key = required_environment("PRUSALINK_API_KEY")
    qs_base_url = required_environment("QS_BASE_URL")
    # The QS and camera APIs normally run on the same Raspberry Pi.
    camera_base_url = os.getenv("CAMERA_BASE_URL", qs_base_url)
    failure_monitor = None
    failure_enabled = os.getenv("FAILURE_MONITOR_ENABLED", "0").lower()
    if failure_enabled not in {"0", "1", "false", "true"}:
        raise ValueError("FAILURE_MONITOR_ENABLED must be 0, 1, false or true")
    if failure_enabled in {"1", "true"}:
        failure_monitor = FailureMonitor(
            FailureDetectorClient(
                os.getenv("FAILURE_BASE_URL", qs_base_url),
                timeout_seconds=float(os.getenv("FAILURE_TIMEOUT_SECONDS", "60")),
            ),
            FailurePolicy(
                threshold=float(os.getenv("FAILURE_THRESHOLD", "0.8")),
                consecutive_frames=int(os.getenv("FAILURE_CONSECUTIVE_FRAMES", "3")),
                interval_seconds=float(os.getenv("FAILURE_INTERVAL_SECONDS", "5")),
                start_delay_seconds=float(os.getenv("FAILURE_START_DELAY_SECONDS", "30")),
                max_errors=int(os.getenv("FAILURE_MAX_ERRORS", "3")),
            ),
            monotonic=time.monotonic,
        )

    slicer_path = Path(
        os.getenv(
            "PRUSASLICER_PATH",
            str(
                Path.home()
                / "apps/prusaslicer/"
                "PrusaSlicer-2.9.1-x86_64.AppImage"
            ),
        )
    )

    printer_service = PrusaLinkService(
        printer_ip,
        api_key,
        request_timeout_seconds=float(os.getenv("PRUSALINK_REQUEST_TIMEOUT_SECONDS", "10")),
        remote_gcode_path=os.getenv(
            "REMOTE_GCODE_PATH",
            "FOLDER/demo.gcode",
        ),
    )
    slicer_service = SlicerService(slicer_path)
    quality_station = QualityStationClient(qs_base_url)
    camera_service = CameraClient(
        camera_base_url,
        download_directory=Path(
            os.getenv(
                "CAMERA_DOWNLOAD_DIR",
                str(
                    PROJECT_DIR
                    / "data/camera_images"
                ),
            )
        ),
    )
    cycle_recorder = CsvCycleRecorder(results_csv)
    cycle_recorder.validate_destination()

    return PrintOrchestrator(
        slicer_service,
        printer_service,
        partial(RobotService, robot_ip),
        quality_station,
        cycle_recorder,
        camera_service,
        failure_monitor=failure_monitor,
        print_poll_interval_seconds=float(
            os.getenv("PRINT_POLL_SECONDS", "15")
        ),
        print_start_timeout_seconds=float(
            os.getenv("PRINT_START_TIMEOUT_SECONDS", "180")
        ),
        print_timeout_seconds=float(
            os.getenv("PRINT_TIMEOUT_SECONDS", str(8 * 60 * 60))
        ),
        max_consecutive_status_errors=int(
            os.getenv("MAX_STATUS_ERRORS", "5")
        ),
        cooling_time_seconds=float(
            os.getenv("PART_COOLING_SECONDS", "0")#60
        ),
    )



def build_single_cycle_request(
    arguments: argparse.Namespace,
) -> CycleRequest:
    base_profile_path = arguments.profile.resolve()
    print_parameters = PrintParameters.from_profile(
        base_profile_path,
        top_solid_layers=arguments.top_solid_layers,
        print_speed=arguments.print_speed,
        extrusion_width=arguments.extrusion_width,
        extrusion_multiplier=arguments.extrusion_multiplier,
        temperature=arguments.temperature,
        fan_speed=arguments.fan_speed,
    )
    generated_profile_path = SlicerProfileGenerator(
        arguments.generated_profiles_dir.resolve()
    ).generate(
        base_profile_path,
        print_parameters,
    )
    LOGGER.info(
        "Generated cycle profile %s with parameters %s.",
        generated_profile_path,
        print_parameters.as_record(),
    )

    return CycleRequest(
        stl_path=arguments.stl.resolve(),
        profile_path=generated_profile_path,
        gcode_path=arguments.gcode.resolve(),
        print_parameters=print_parameters.as_record(),
    )


def run_experiment(
    arguments: argparse.Namespace,
) -> tuple[CycleResult, ...]:
    parameter_overrides = {
        "--top-solid-layers": arguments.top_solid_layers,
        "--print-speed": arguments.print_speed,
        "--extrusion-width": arguments.extrusion_width,
        "--extrusion-multiplier": arguments.extrusion_multiplier,
        "--temperature": arguments.temperature,
        "--fan-speed": arguments.fan_speed,
    }
    supplied_overrides = [
        name
        for name, value in parameter_overrides.items()
        if value is not None
    ]
    if supplied_overrides:
        raise ValueError(
            "Experiment parameters come from the CSV plan; remove CLI "
            f"overrides: {', '.join(supplied_overrides)}."
        )

    start_cycle = arguments.experiment_start_cycle
    end_cycle = arguments.experiment_cycles

    if start_cycle > end_cycle:
        raise ValueError(
            "--experiment-start-cycle must not be greater than "
            "--experiment-cycles."
        )

    experiment_plan_path = arguments.experiment_plan.resolve()
    if arguments.reuse_experiment_plan:
        if arguments.experiment_plan_seed is not None:
            raise ValueError(
                "--experiment-plan-seed cannot be combined with "
                "--reuse-experiment-plan."
            )
        if not experiment_plan_path.is_file():
            raise ValueError(
                "Cannot reuse missing experiment plan: "
                f"{experiment_plan_path}"
            )
        LOGGER.info(
            "Reusing existing experiment plan %s.",
            experiment_plan_path,
        )
    else:
        generated_plan = generate_experiment_plan(
            experiment_plan_path,
            sample_count=MAX_EXPERIMENT_CYCLES,
            seed=arguments.experiment_plan_seed,
        )
        LOGGER.info(
            "Generated new experiment plan %s with seed %s; archived "
            "copy: %s.",
            generated_plan.path,
            generated_plan.seed,
            generated_plan.archive_path,
        )

    complete_plan = load_experiment_plan(
        experiment_plan_path,
        expected_cycle_count=MAX_EXPERIMENT_CYCLES,
    )

    selected_plan = complete_plan[start_cycle - 1:end_cycle]

    LOGGER.info(
        "Loaded %s valid plan entries; running entries %s through %s "
        "(%s cycles).",
        len(complete_plan),
        start_cycle,
        end_cycle,
        len(selected_plan),
    )

    orchestrator = build_orchestrator(arguments.results_csv.resolve())
    runner = ExperimentRunner(
        orchestrator,
        SlicerProfileGenerator(
            arguments.generated_profiles_dir.resolve()
        ),
        arguments.gcode.resolve().parent,
    )
    return runner.run(
        selected_plan,
        stl_path=arguments.stl.resolve(),
        base_profile_path=arguments.profile.resolve(),
    )


def archive_failure_images(source: Path, destination: Path) -> int:
    """Copy snapshots without overwriting any previously archived file."""
    destination.mkdir(parents=True, exist_ok=True)
    count = 0
    for snapshot in sorted(source.glob("failure_*.jpg")):
        target = destination / snapshot.name
        if target.exists():
            if target.read_bytes() != snapshot.read_bytes():
                raise RuntimeError(f"Archive collision: {target}")
        else:
            with snapshot.open("rb") as incoming, target.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
        count += 1
    LOGGER.info("Archived %s failure images in %s", count, destination)
    return count


def run_full_series(arguments: argparse.Namespace) -> tuple[CycleResult, ...]:
    results_csv = arguments.results_csv.resolve()
    if results_csv.exists():
        raise ValueError(f"Use a new results CSV for a new series: {results_csv}")
    archive = (arguments.failure_images_archive_dir or
               results_csv.with_name(f"{results_csv.stem}_failure_images")).resolve()
    # Reserving the whole directory prevents reuse of existing numbered prints.
    archive.mkdir(parents=True, exist_ok=arguments.start_print_number > 1)
    print_numbers = range(arguments.start_print_number,
                          arguments.start_print_number + arguments.repeat)
    for number in print_numbers:
        if (archive / str(number)).exists():
            raise ValueError(f"Print archive already exists: {archive / str(number)}")
    temporary_images = PROJECT_DIR / "data/tmp_failure_images"
    if any(temporary_images.glob("failure_*.jpg")):
        archive_failure_images(temporary_images, archive / "previous_session")
    orchestrator = build_orchestrator(results_csv)
    if orchestrator.failure_monitor is None:
        raise ValueError("Image series requires FAILURE_MONITOR_ENABLED=1")
    source = orchestrator.failure_monitor.source
    temporary_images = source.image_directory
    results = []
    for number in print_numbers:
        destination = archive / str(number)
        destination.mkdir(exist_ok=False)
        for snapshot in temporary_images.glob("failure_*.jpg"):
            snapshot.unlink()
        cycle_arguments = argparse.Namespace(**vars(arguments))
        cycle_arguments.gcode = arguments.gcode.with_name(
            f"{arguments.gcode.stem}_{number:03d}{arguments.gcode.suffix}"
        )
        # Write a persistent copy as each score arrives, including on interruption.
        source.archive_directory = destination
        LOGGER.info("Starting print %s (series through %s); failure archive: %s",
                    number, print_numbers.stop - 1, destination)
        try:
            request = build_single_cycle_request(cycle_arguments)
            results.append(orchestrator.run_single_print_cycle(request))
        finally:
            # A copy failure propagates: never start another print or clear tmp.
            archive_failure_images(temporary_images, destination)
            source.archive_directory = None
    return tuple(results)


def main(arguments: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    #######################################################################
    ntfy_handler = NtfyHandler()
    ntfy_handler.setLevel(logging.WARNING)

    ntfy_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        )
    )
    #######################################################################
    logging.getLogger().addHandler(ntfy_handler)

    parsed_arguments = parse_arguments(arguments)

    try:
        if parsed_arguments.mode == "full" and (
            parsed_arguments.repeat > 1 or parsed_arguments.failure_images_archive_dir
            or parsed_arguments.start_print_number != 1
        ):
            results = run_full_series(parsed_arguments)
            print(json.dumps({"completed_cycles": len(results),
                              "results": [result.as_dict() for result in results]},
                             indent=2, ensure_ascii=False))
            return 0
        if parsed_arguments.mode == "experiment":
            results = run_experiment(parsed_arguments)
            print(
                json.dumps(
                    {
                        "mode": "experiment",
                        "completed_cycles": len(results),
                        "results": [
                            result.as_dict()
                            for result in results
                        ],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        request = build_single_cycle_request(parsed_arguments)
        orchestrator = build_orchestrator(
            parsed_arguments.results_csv.resolve()
        )

        if parsed_arguments.mode == "preflight":
            orchestrator.run_preflight(request)
            LOGGER.info(
                "Preflight passed. No robot movement was performed."
            )
            return 0

        if parsed_arguments.mode == "robot-qs":
            result = orchestrator.run_handling_and_measurement_cycle(
                request
            )
        else:
            result = orchestrator.run_single_print_cycle(request)

    except (CycleExecutionError, RuntimeError, ValueError, OSError) as error:
        LOGGER.error("%s", error)
        return 1

    print(
        json.dumps(
            result.as_dict(),
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

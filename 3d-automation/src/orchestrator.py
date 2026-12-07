from __future__ import annotations

import hashlib
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, ContextManager, Mapping, Protocol
from printer.failure_monitor import FailureMonitor


LOGGER = logging.getLogger(__name__)


class SlicerServiceProtocol(Protocol):
    def is_available(self) -> bool: ...

    def send_stl_to_slicer(
        self,
        stl_file_path: Path,
        profile: Path,
        gcode_file_path: Path,
    ) -> bool: ...


class PrinterServiceProtocol(Protocol):
    def wait_until_connected(
        self,
        retries: int = 10,
        delay_seconds: float = 3,
    ) -> bool: ...

    def upload_gcode(
        self,
        gcode_file_path: Path,
        *,
        start_after_upload: bool = False,
    ) -> bool: ...

    def start_print_job(self) -> bool: ...

    def get_printer_state(self) -> str | None: ...

    def get_current_job_id(self) -> int | None: ...

    def cancel_print_job(self, expected_job_id: int) -> bool: ...




class RobotServiceProtocol(Protocol):
    def check_connection(self) -> None: ...

    def initialize(self) -> None: ...

    def prepare_part_for_measurement(self) -> bool: ...

    def complete_part_handling_after_measurement(self) -> None: ...


class QualityStationProtocol(Protocol):
    def health(self) -> bool: ...

    def measure(self) -> dict[str, float]: ...


class CameraServiceProtocol(Protocol):
    download_directory: Path

    def health(self) -> bool: ...

    def capture_still(
        self,
        cycle_id: str,
    ) -> str: ...


class CycleRecorderProtocol(Protocol):
    def record(self, result: "CycleResult") -> None: ...


class CycleStage(str, Enum):
    PREFLIGHT = "preflight"
    SLICING = "slicing"
    UPLOADING = "uploading"
    STARTING_PRINT = "starting_print"
    WAITING_FOR_PRINT = "waiting_for_print"
    CAMERA_CAPTURE = "camera_capture"
    COOLING = "cooling"
    ROBOT_HANDLING = "robot_handling"
    MEASURING = "measuring"
    RECORDING = "recording"
    COMPLETED = "completed"


class CycleStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"


class CycleExecutionError(RuntimeError):
    """Failure of one explicitly identified end-to-end cycle stage."""

    def __init__(self, stage: CycleStage, message: str) -> None:
        self.stage = stage
        super().__init__(f"Cycle failed during {stage.value}: {message}")


@dataclass(frozen=True)
class CycleRequest:
    stl_path: Path
    profile_path: Path
    gcode_path: Path
    print_parameters: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CycleResult:
    cycle_id: str
    mode: str
    status: CycleStatus
    stage: CycleStage
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    stl_path: Path
    profile_path: Path
    gcode_path: Path
    profile_sha256: str
    print_parameters: Mapping[str, str]
    print_time_seconds: float | None = None
    measurements: Mapping[str, float] = field(default_factory=dict)
    printer_states: tuple[str, ...] = ()
    camera_image_path: str | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "cycle_id": self.cycle_id,
            "mode": self.mode,
            "status": self.status.value,
            "stage": self.stage.value,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "duration_seconds": round(self.duration_seconds, 3),
            "print_time_seconds": (
                None
                if self.print_time_seconds is None
                else round(self.print_time_seconds, 3)
            ),
            "stl_path": str(self.stl_path),
            "profile_path": str(self.profile_path),
            "gcode_path": str(self.gcode_path),
            "profile_sha256": self.profile_sha256,
            "print_parameters": dict(self.print_parameters),
            "measurements": dict(self.measurements),
            "printer_states": list(self.printer_states),
            "camera_image_path": self.camera_image_path,
            "error": self.error,
        }


RobotServiceFactory = Callable[
    [],
    ContextManager[RobotServiceProtocol],
]


class PrintOrchestrator:
    """
    Execute one bounded print, handling and measurement cycle.

    A failed stage aborts the cycle immediately, except for a failed QS
    measurement, which produces fixed penalty values so that robot handling
    and the experiment can continue. Measurement never starts after a robot
    error and the robot never starts before a newly started print was observed
    as active and subsequently finished.
    """

    ACTIVE_PRINT_STATES = frozenset({"PRINTING", "PAUSED"})
    FAILED_PRINT_STATES = frozenset({"STOPPED", "ERROR", "ATTENTION"})
    READY_PRINT_STATES = frozenset({"IDLE", "FINISHED"})
    REQUIRED_MEASUREMENTS = ("Ra", "Rz")
    MEASUREMENT_PENALTY_VALUE = 100.0

    def __init__(
        self,
        slicer_service: SlicerServiceProtocol,
        printer_service: PrinterServiceProtocol,
        robot_service_factory: RobotServiceFactory,
        quality_station: QualityStationProtocol,
        cycle_recorder: CycleRecorderProtocol,
        camera_service: CameraServiceProtocol | None = None,
        *,
        print_poll_interval_seconds: float = 15.0,
        print_start_timeout_seconds: float = 180.0,
        print_timeout_seconds: float = 8 * 60 * 60,
        max_consecutive_status_errors: int = 5,
        cooling_time_seconds: float = 0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        failure_monitor: FailureMonitor | None = None,
    ) -> None:
        if print_poll_interval_seconds < 0:
            raise ValueError("print_poll_interval_seconds must not be negative")
        if print_start_timeout_seconds <= 0:
            raise ValueError("print_start_timeout_seconds must be positive")
        if print_timeout_seconds <= 0:
            raise ValueError("print_timeout_seconds must be positive")
        if max_consecutive_status_errors <= 0:
            raise ValueError("max_consecutive_status_errors must be positive")
        if cooling_time_seconds < 0:
            raise ValueError("cooling_time_seconds must not be negative")

        self.slicer_service = slicer_service
        self.printer_service = printer_service
        self.robot_service_factory = robot_service_factory
        self.quality_station = quality_station
        self.cycle_recorder = cycle_recorder
        self.camera_service = camera_service
        self.failure_monitor = failure_monitor

        self.print_poll_interval_seconds = print_poll_interval_seconds
        self.print_start_timeout_seconds = print_start_timeout_seconds
        self.print_timeout_seconds = print_timeout_seconds
        self.max_consecutive_status_errors = max_consecutive_status_errors
        self.cooling_time_seconds = cooling_time_seconds

        self._sleep = sleep
        self._monotonic = monotonic
        self._last_cycle_had_penalty = False # new

    def run_preflight(
        self,
        request: CycleRequest,
        *,
        include_printer: bool = True,
    ) -> None:
        """Check files, QS and printer without starting or moving hardware."""
        self._validate_request_paths(request)

        if include_printer and not self.slicer_service.is_available():
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                "PrusaSlicer is missing or not executable.",
            )

        self._wait_for_quality_station_health()

        if include_printer and self.failure_monitor is not None:
            try:
                self.failure_monitor.health()
            except Exception as error:
                raise CycleExecutionError(
                    CycleStage.PREFLIGHT, f"Failure detector not ready: {error}"
                ) from error

        if (
            include_printer
            and self.camera_service is not None
        ):
            try:
                if not self.camera_service.health():
                    raise CycleExecutionError(
                        CycleStage.PREFLIGHT,
                        "Camera API is not healthy.",
                    )

            except CycleExecutionError:
                raise

            except Exception as error:
                raise CycleExecutionError(
                    CycleStage.PREFLIGHT,
                    (
                        "Camera health check failed: "
                        f"{error}"
                    ),
                ) from error

        try:
            with self.robot_service_factory() as robot_service:
                robot_service.check_connection()
        except Exception as error:
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                f"Robot connection check failed: {error}",
            ) from error

        if not include_printer:
            return

        if not self.printer_service.wait_until_connected():
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                "Printer is not connected.",
            )

        state = self.printer_service.get_printer_state()
        if state is None:
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                "Printer state could not be read.",
            )

        normalized_state = state.upper()
        if normalized_state not in self.READY_PRINT_STATES:
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                "Printer must be IDLE or FINISHED before a cycle, "
                f"but reported {normalized_state}.",
            )

    def run_single_print_cycle(self, request: CycleRequest) -> CycleResult:
        return self._run_cycle(
            request,
            mode="full",
            include_print=True,
        )

    def run_handling_and_measurement_cycle(
        self,
        request: CycleRequest,
    ) -> CycleResult:
        """
        Run only robot handling and QS measurement with an existing part.

        This is the hardware integration step before the first full cycle.
        """
        return self._run_cycle(
            request,
            mode="robot-qs",
            include_print=False,
        )

    def _run_cycle(
        self,
        request: CycleRequest,
        *,
        mode: str,
        include_print: bool,
    ) -> CycleResult:
        cycle_id = uuid.uuid4().hex
        started_at = datetime.now(timezone.utc)
        started_monotonic = self._monotonic()
        stage = CycleStage.PREFLIGHT
        profile_sha256 = ""
        printer_states: tuple[str, ...] = ()
        measurements: dict[str, float] = {}
        measurement_error: str | None = None
        camera_image_path: str | None = None
        print_time_seconds: float | None = None

        LOGGER.info(
            "Starting %s cycle %s.",
            mode,
            cycle_id,
        )

        try:
            self.run_preflight(
                request,
                include_printer=include_print,
            )
            profile_sha256 = self._sha256_file(request.profile_path)

            if include_print:
                stage = CycleStage.SLICING
                LOGGER.info("Cycle %s: slicing STL.", cycle_id)
                if not self.slicer_service.send_stl_to_slicer(
                    request.stl_path,
                    request.profile_path,
                    request.gcode_path,
                ):
                    raise CycleExecutionError(
                        stage,
                        "PrusaSlicer did not create a valid G-code file.",
                    )

                if self.failure_monitor is not None:
                    # Complete QS movements before starting a monitored print.
                    # Otherwise those movements would leave the initial print unobserved.
                    stage = CycleStage.ROBOT_HANDLING
                    self._prepare_qs_before_print_wait(cycle_id)

                stage = CycleStage.UPLOADING
                LOGGER.info("Cycle %s: uploading G-code.", cycle_id)
                if not self.printer_service.upload_gcode(
                    request.gcode_path,
                    start_after_upload=True,
                ):
                    raise CycleExecutionError(
                        stage,
                        "G-code upload with automatic print start failed.",
                    )

                stage = CycleStage.STARTING_PRINT
                LOGGER.info(
                    "Cycle %s: print start was requested atomically with "
                    "the upload.",
                    cycle_id,
                )
                if self.failure_monitor is None:
                    self._prepare_qs_before_print_wait(cycle_id)

                stage = CycleStage.WAITING_FOR_PRINT
                print_wait_started = self._monotonic()
                printer_states = self.wait_until_print_finished()
                print_time_seconds = self._monotonic() - print_wait_started

                if self.camera_service is not None:
                    stage = CycleStage.CAMERA_CAPTURE

                    LOGGER.info(
                        "Cycle %s: capturing camera image "
                        "before handling.",
                        cycle_id,
                    )

                    filename = (
                        self.camera_service.capture_still(
                            cycle_id
                        )
                    )

                    image_file = (
                        self.camera_service.download_directory / filename
                    ).resolve()

                    camera_image_path = image_file.as_uri()

                    LOGGER.info(
                        "Cycle %s: camera image saved as %s.",
                        cycle_id,
                        camera_image_path,
                    )

                stage = CycleStage.COOLING
                #if self.cooling_time_seconds > 0:
                    #LOGGER.info(
                        #"Cycle %s: waiting %.1f seconds before handling.",
                        #cycle_id,
                        #self.cooling_time_seconds,
                    #)
                    #self._sleep(self.cooling_time_seconds)

            stage = CycleStage.ROBOT_HANDLING
            LOGGER.info("Cycle %s: starting robot handling.", cycle_id)
            with self.robot_service_factory() as robot_service:
                robot_service.initialize()
                handling_succeeded = (
                    robot_service.prepare_part_for_measurement()
                )

                if not handling_succeeded:
                    raise CycleExecutionError(
                        CycleStage.ROBOT_HANDLING,
                        "Final push failed. Robot recovery returned the "
                        "robot to a safe position, but the part or fixture "
                        "must be inspected manually.",
                    )

                else:
                    # robot_service.open_gripper()
                    stage = CycleStage.MEASURING
                    LOGGER.info(
                        "Cycle %s: part is under the probe; starting QS "
                        "measurement.",
                        cycle_id,
                    )

                    stage = CycleStage.MEASURING
                    LOGGER.info(
                        "Cycle %s: part is under the probe; starting QS "
                        "measurement.",
                        cycle_id,
                    )

                    #####################################################################
                    #mittelwertmessung
                    ZIEL_ERFOLGE = 1      # <-- Ihr X: Wie viele ERFOLGREICHE Messungen Sie wollen
                    MAX_VERSUCHE_GESAMT = 3  # <-- Ihr Y: Wie viele Messungen INSGESAMT maximal durchgeführt werden (Y muss >= X sein)
                    PAUSE_SEKUNDEN = 5.0  # <-- Sekunden zwischen den Versuchen

                    erfolgreiche_ra_werte = []
                    erfolgreiche_rz_werte = []
                    total_attempts = 0
                    last_exception: Exception | None = None

                    # Schleife läuft, bis X Erfolge da sind ODER insgesamt Y-mal versucht wurde
                    while len(erfolgreiche_ra_werte) < ZIEL_ERFOLGE and total_attempts < MAX_VERSUCHE_GESAMT:
                        total_attempts += 1
                        
                        # Pause vor jedem weiteren Versuch (ab dem 2. Versuch)
                        if total_attempts > 1:
                            self._sleep(PAUSE_SEKUNDEN)

                        try:
                            einzel_messung = self._validate_measurements(
                                self.quality_station.measure()
                            )
                            
                            erfolgreiche_ra_werte.append(einzel_messung["Ra"])
                            erfolgreiche_rz_werte.append(einzel_messung["Rz"])

                            LOGGER.info(
                                "Cycle %s: QS measurement succeeded (Success %d/%d, Attempt %d/%d); Ra=%s um, Rz=%s um.",
                                cycle_id,
                                len(erfolgreiche_ra_werte),
                                ZIEL_ERFOLGE,
                                total_attempts,
                                MAX_VERSUCHE_GESAMT,
                                einzel_messung["Ra"],
                                einzel_messung["Rz"],
                            )
                        except Exception as error:
                            last_exception = error
                            LOGGER.warning(
                                "Cycle %s: QS measurement failed (Attempt %d/%d).",
                                cycle_id,
                                total_attempts,
                                MAX_VERSUCHE_GESAMT,
                                exc_info=True,
                            )

                    # --- Auswertung nach Beendigung der Schleife ---
                    if erfolgreiche_ra_werte:
                        # Mittelwert aus allen erfolgreichen Werten berechnen (können auch weniger als X sein, falls Limit Y griff)
                        measurements = {
                            "Ra": sum(erfolgreiche_ra_werte) / len(erfolgreiche_ra_werte),
                            "Rz": sum(erfolgreiche_rz_werte) / len(erfolgreiche_rz_werte)
                        }
                        LOGGER.info(
                            "Cycle %s: QS measurement finished. Average calculated from %d successful measurements (Total attempts: %d/%d): Ra=%s um, Rz=%s um.",
                            cycle_id,
                            len(erfolgreiche_ra_werte),
                            total_attempts,
                            MAX_VERSUCHE_GESAMT,
                            measurements["Ra"],
                            measurements["Rz"],
                        )
                    else:
                        # Penalty greift NUR, wenn von allen Y Versuchen kein einziger erfolgreich war
                        measurement_error = (
                            f"QS measurement failed. All {total_attempts} attempts resulted in errors. "
                            f"Last error: {type(last_exception).__name__}: {last_exception}"
                        )
                        measurements = {
                            parameter: self.MEASUREMENT_PENALTY_VALUE
                            for parameter in self.REQUIRED_MEASUREMENTS
                        }
                        LOGGER.warning(
                            "Cycle %s: No QS measurement succeeded after reaching total limit of %d attempts. Saving temporary penalty values "
                            "Ra=%.1f um and Rz=%.1f um.",
                            cycle_id,
                            MAX_VERSUCHE_GESAMT,
                            measurements["Ra"],
                            measurements["Rz"],
                        )


                    #####################################################################
                    #keine mittelwert messung
                    #MAX_RETRIES = 5  # <-- ÄNDERN SIE DIESE ZAHL NACH IHREN WÜNSCHEN
                    #total_allowed_attempts = 1 + MAX_RETRIES
                    #last_exception: Exception | None = None

                    #for attempt in range(1, total_allowed_attempts + 1):
                    #    try:
                    #        measurements = self._validate_measurements(
                    #            self.quality_station.measure()
                    #        )
                    #        LOGGER.info(
                    #            "Cycle %s: QS measurement completed successfully on attempt %d/%d; Ra=%s um, Rz=%s um.",
                    #            cycle_id,
                    #            attempt,
                    #            total_allowed_attempts,
                    #           measurements["Ra"],
                    #            measurements["Rz"],
                    #        )
                    # #       break
                    #    except Exception as error:
                    #        last_exception = error
                    #        LOGGER.warning(
                    #            "Cycle %s: QS measurement attempt %d/%d failed.",
                    #            cycle_id,
                    #            attempt,
                    #            total_allowed_attempts,
                    #            exc_info=True,
                    #        )
                    #        self._sleep(5)  # Optional: kurze Pause zwischen den Versuchen
                    #else:
                    #    # Wird nur ausgeführt, wenn alle Versuche fehlgeschlagen sind (kein break)
                    #    measurement_error = (
                    #        f"QS measurement failed after {total_allowed_attempts} attempts. "
                    #        f"Last error: {type(last_exception).__name__}: {last_exception}"
                    #    )
                    #    measurements = {
                    #        parameter: self.MEASUREMENT_PENALTY_VALUE
                    #        for parameter in self.REQUIRED_MEASUREMENTS
                    #    }
                    #    LOGGER.warning(
                    #        "Cycle %s: All QS measurement attempts failed. Saving temporary penalty values "
                    #        "Ra=%.1f um and Rz=%.1f um.",
                    #        cycle_id,
                    #        measurements["Ra"],
                    #        measurements["Rz"],
                    #    )

                    ##############################################################################################    
                    #try:
                    #    measurements = self._validate_measurements(
                    #        self.quality_station.measure()
                    #    )

                    #except Exception as first_error:
                    #    LOGGER.warning(
                    #        "Cycle %s: first QS measurement failed. "
                    #        "Starting exactly one additional measurement.",
                    #        cycle_id,
                    #        exc_info=True,
                    #    )

                    #    try:
                    #        measurements = self._validate_measurements(
                    #            self.quality_station.measure()
                    #        )
                    #    except Exception as second_error:
                    #        measurement_error = (
                    #            "QS measurement failed twice; penalty "
                    #            "values were used. First error: "
                    #            f"{type(first_error).__name__}: "
                    #            f"{first_error}; second error: "
                    #            f"{type(second_error).__name__}: "
                    #            f"{second_error}"
                    #        )
                    #        measurements = {
                    #            parameter: self.MEASUREMENT_PENALTY_VALUE
                    #            for parameter in self.REQUIRED_MEASUREMENTS
                    #        }
                    #        LOGGER.warning(
                    #            "Cycle %s: second QS measurement also "
                    #            "failed. Saving temporary penalty values "
                    #            "Ra=%.1f um and Rz=%.1f um.",
                    #            cycle_id,
                    #            measurements["Ra"],
                    #            measurements["Rz"],
                    #            exc_info=True,
                    #        )
                    #    else:
                    #        LOGGER.info(
                    #            "Cycle %s: second QS measurement succeeded; "
                    #            "Ra=%s um, Rz=%s um.",
                    #            cycle_id,
                    #            measurements["Ra"],
                    #            measurements["Rz"],
                    #        )

                    #else:
                    #    LOGGER.info(
                    #        "Cycle %s: QS measurement completed; Ra=%s um, "
                    #        "Rz=%s um.",
                    #        cycle_id,
                    #        measurements["Ra"],
                    #        measurements["Rz"],
                    #    )

                    ################################################################
                    self._last_cycle_had_penalty = any(
                        value == self.MEASUREMENT_PENALTY_VALUE
                        for value in measurements.values()
                    )
                    ################################################################

                    stage = CycleStage.ROBOT_HANDLING
                    LOGGER.info("Cycle %s: removing measured part from quality station.", cycle_id)
                    robot_service.complete_part_handling_after_measurement()

            finished_at = datetime.now(timezone.utc)
            result = CycleResult(
                cycle_id=cycle_id,
                mode=mode,
                status=CycleStatus.COMPLETED,
                stage=CycleStage.COMPLETED,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=self._monotonic() - started_monotonic,
                stl_path=request.stl_path,
                profile_path=request.profile_path,
                gcode_path=request.gcode_path,
                profile_sha256=profile_sha256,
                print_parameters=dict(request.print_parameters),
                print_time_seconds=print_time_seconds,
                measurements=measurements,
                printer_states=printer_states,
                camera_image_path=camera_image_path,
                error=measurement_error,
            )

            stage = CycleStage.RECORDING
            self.cycle_recorder.record(result)

            if measurement_error is None:
                LOGGER.info(
                    "Cycle %s completed: Ra=%s um, Rz=%s um.",
                    cycle_id,
                    measurements["Ra"],
                    measurements["Rz"],
                )
            else:
                LOGGER.warning(
                    "Cycle %s completed with measurement penalty: "
                    "Ra=%s um, Rz=%s um.",
                    cycle_id,
                    measurements["Ra"],
                    measurements["Rz"],
                )
            return result

        except Exception as error:
            failure = (
                error
                if isinstance(error, CycleExecutionError)
                else CycleExecutionError(stage, str(error))
            )
            finished_at = datetime.now(timezone.utc)
            failed_result = CycleResult(
                cycle_id=cycle_id,
                mode=mode,
                status=CycleStatus.FAILED,
                stage=failure.stage,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=self._monotonic() - started_monotonic,
                stl_path=request.stl_path,
                profile_path=request.profile_path,
                gcode_path=request.gcode_path,
                profile_sha256=profile_sha256,
                print_parameters=dict(request.print_parameters),
                print_time_seconds=print_time_seconds,
                measurements=measurements,
                printer_states=printer_states,
                camera_image_path=camera_image_path,
                error=str(failure),
            )

            try:
                self.cycle_recorder.record(failed_result)
            except Exception:
                LOGGER.exception(
                    "Could not record failed cycle %s.",
                    cycle_id,
                )

            LOGGER.exception("Cycle %s aborted.", cycle_id)

            if failure is error:
                raise
            raise failure from error

    def _prepare_qs_before_print_wait(self, cycle_id: str) -> None:
        with self.robot_service_factory() as robot_service:
            robot_service.initialize()
            robot_service.complete_part_handling_after_measurement()

            if self._last_cycle_had_penalty:
                LOGGER.info(
                    "Cycle %s: had penalty running QS recovery procedure.",
                    cycle_id,
                )
                robot_service.recover_after_final_push_collision()
                self._last_cycle_had_penalty = False # reset flag

    def wait_until_print_finished(self) -> tuple[str, ...]:
        """
        Wait for the newly started print to become active and then finish.

        Requiring an observed active state prevents a stale FINISHED state
        from the previous print from starting the robot prematurely.
        """
        wait_started = self._monotonic()
        start_deadline = wait_started + self.print_start_timeout_seconds
        finish_deadline = wait_started + self.print_timeout_seconds

        active_print_observed = False
        monitored_job_id: int | None = None
        consecutive_job_id_errors = 0
        if self.failure_monitor is not None:
            self.failure_monitor.reset()
        consecutive_status_errors = 0
        observed_states: list[str] = []

        while self._monotonic() <= finish_deadline:
            state = self.printer_service.get_printer_state()

            if state is None:
                consecutive_status_errors += 1
                LOGGER.warning(
                    "Printer state unavailable (%s/%s).",
                    consecutive_status_errors,
                    self.max_consecutive_status_errors,
                )

                if (
                    consecutive_status_errors
                    >= self.max_consecutive_status_errors
                ):
                    raise CycleExecutionError(
                        CycleStage.WAITING_FOR_PRINT,
                        "Printer status was unavailable too many times.",
                    )
            else:
                consecutive_status_errors = 0
                normalized_state = state.upper()

                if (
                    not observed_states
                    or observed_states[-1] != normalized_state
                ):
                    observed_states.append(normalized_state)
                    LOGGER.info(
                        "Printer state changed to %s.",
                        normalized_state,
                    )

                if normalized_state in self.ACTIVE_PRINT_STATES:
                    if self.failure_monitor is not None:
                        current_job_id = self.printer_service.get_current_job_id()
                        if current_job_id is None:
                            consecutive_job_id_errors += 1
                            LOGGER.warning("Printer job ID unavailable (%s/%s); retrying before monitoring.",
                                           consecutive_job_id_errors, self.max_consecutive_status_errors)
                            self.failure_monitor.observe(None)
                            if consecutive_job_id_errors >= self.max_consecutive_status_errors:
                                raise CycleExecutionError(
                                    CycleStage.WAITING_FOR_PRINT,
                                    "Cannot identify monitored job after repeated attempts; inspect printer manually.",
                                )
                            self._sleep(min(self.print_poll_interval_seconds,
                                            self.failure_monitor.policy.interval_seconds))
                            continue
                        consecutive_job_id_errors = 0
                        if monitored_job_id is None:
                            monitored_job_id = current_job_id
                        elif current_job_id != monitored_job_id:
                            raise CycleExecutionError(
                                CycleStage.WAITING_FOR_PRINT,
                                "Print job changed during monitoring; replacement job not cancelled.",
                            )
                    active_print_observed = True

                if normalized_state == "FINISHED":
                    if active_print_observed:
                        return tuple(observed_states)

                    LOGGER.info(
                        "Ignoring FINISHED until the new print is active."
                    )

                if normalized_state in self.FAILED_PRINT_STATES:
                    raise CycleExecutionError(
                        CycleStage.WAITING_FOR_PRINT,
                        f"Printer reported {normalized_state}.",
                    )

            if self.failure_monitor is not None:
                reason = self.failure_monitor.observe(state.upper() if state else None)
                if reason is not None:
                    self._abort_monitored_print(monitored_job_id, reason)

            if (
                not active_print_observed
                and self._monotonic() > start_deadline
            ):
                raise CycleExecutionError(
                    CycleStage.WAITING_FOR_PRINT,
                    "The printer never entered PRINTING or PAUSED after "
                    "the start command.",
                )

            interval = self.print_poll_interval_seconds
            if self.failure_monitor is not None:
                interval = min(interval, self.failure_monitor.policy.interval_seconds)
                if state == "PRINTING" and self.failure_monitor.next_sample is not None:
                    interval = min(interval, max(0, self.failure_monitor.next_sample - self._monotonic()))
            self._sleep(interval)

        raise CycleExecutionError(
            CycleStage.WAITING_FOR_PRINT,
            "Maximum print duration exceeded.",
        )

    def _abort_monitored_print(self, job_id: int | None, reason: str) -> None:
        """Always end this cycle; never proceed to robot handling after an alarm."""
        if job_id is None or not self.printer_service.cancel_print_job(job_id):
            raise CycleExecutionError(
                CycleStage.WAITING_FOR_PRINT,
                f"{reason}; cancellation unconfirmed. Inspect printer manually.",
            )
        # DELETE acknowledges a request. Confirm a terminal state separately.
        for _ in range(10):
            state = self.printer_service.get_printer_state()
            if state in {"STOPPED", "IDLE", "FINISHED"}:
                raise CycleExecutionError(
                    CycleStage.WAITING_FOR_PRINT,
                    f"{reason}; job {job_id} stopped (state={state}).",
                )
            self._sleep(1.0)
        raise CycleExecutionError(
            CycleStage.WAITING_FOR_PRINT,
            f"{reason}; cancellation accepted but stop not confirmed. Inspect printer manually.",
        )

    @staticmethod
    def _validate_request_paths(request: CycleRequest) -> None:
        if not request.stl_path.is_file():
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                f"STL file not found: {request.stl_path}",
            )

        if not request.profile_path.is_file():
            raise CycleExecutionError(
                CycleStage.PREFLIGHT,
                f"Slicer profile not found: {request.profile_path}",
            )

        request.gcode_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

    @classmethod
    def _validate_measurements(
        cls,
        measurements: Mapping[str, object],
    ) -> dict[str, float]:
        validated: dict[str, float] = {}

        for parameter in cls.REQUIRED_MEASUREMENTS:
            raw_value = measurements.get(parameter)
            if isinstance(raw_value, bool):
                raw_value = None

            try:
                value = float(raw_value)  # type: ignore[arg-type]
            except (TypeError, ValueError) as error:
                raise CycleExecutionError(
                    CycleStage.MEASURING,
                    f"QS result {parameter!r} is missing or not numeric.",
                ) from error

            if not math.isfinite(value):
                raise CycleExecutionError(
                    CycleStage.MEASURING,
                    f"QS result {parameter!r} is not finite.",
                )

            validated[parameter] = value

        return validated

    def _wait_for_quality_station_health(
    self,
    *,
    timeout_seconds: float = 300.0,
    retry_interval_seconds: float = 10.0,
    ) -> None:
        """Wait for the quality-station API to become healthy."""
        deadline = time.monotonic() + timeout_seconds
        attempts = 0
        last_failure = "Quality-station API reported an unhealthy state."
        last_exception: Exception | None = None

        while True:
            attempts += 1

            try:
                if self.quality_station.health():
                    return

                last_failure = (
                    "Quality-station API reported an unhealthy state."
                )
                last_exception = None

            except Exception as error:
                last_exception = error
                last_failure = f"{type(error).__name__}: {error}"

            remaining_seconds = deadline - time.monotonic()

            if remaining_seconds <= 0:
                break

            time.sleep(
                min(retry_interval_seconds, remaining_seconds)
            )

        cycle_error = CycleExecutionError(
            CycleStage.PREFLIGHT,
            "Quality-station did not become healthy within "
            f"{timeout_seconds:.0f} seconds after {attempts} attempts. "
            f"Last failure: {last_failure}",
        )

        if last_exception is not None:
            raise cycle_error from last_exception

        raise cycle_error

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(64 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

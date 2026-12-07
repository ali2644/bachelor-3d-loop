import math
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from fastapi import HTTPException

from orchestrator import CycleExecutionError, PrintOrchestrator, CycleRequest
from printer.failure_monitor import FailureDetectorClient, FailureMonitor, FailurePolicy, validate_score
from printer.prusalink_service import PrusaLinkService
from qs import failure_api


class Clock:
    now = 0.0
    def __call__(self):
        return self.now
    def sleep(self, seconds):
        self.now += seconds


class FailurePolicyTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.source = Mock()
        self.monitor = FailureMonitor(self.source, FailurePolicy(start_delay_seconds=0), self.clock)

    def observe(self, value, state="PRINTING"):
        self.source.score.return_value = value
        result = self.monitor.observe(state)
        self.clock.sleep(5)
        return result

    def test_requires_three_consecutive_high_scores(self):
        for score in (0.9, 0.99, 0.1, 0.9, 0.9):
            self.assertIsNone(self.observe(score))
        self.assertIn("Spaghetti", self.observe(0.9))

    def test_threshold_is_strict_and_invalid_scores_do_not_count(self):
        for score in (0.8, 0.9, math.nan, 0.9, 0.8):
            self.assertIsNone(self.observe(score))
        self.assertEqual(self.monitor.high_count, 0)

    def test_delay_and_interval(self):
        self.monitor = FailureMonitor(self.source, FailurePolicy(start_delay_seconds=30), self.clock)
        self.source.score.return_value = 0.1
        self.monitor.observe("PRINTING")
        self.clock.sleep(29)
        self.monitor.observe("PRINTING")
        self.source.score.assert_not_called()
        self.clock.sleep(1)
        self.monitor.observe("PRINTING")
        self.monitor.observe("PRINTING")
        self.source.score.assert_called_once()

    def test_pause_and_missing_state_reset_streak_without_capture(self):
        for state in ("PAUSED", None, "FINISHED", "IDLE"):
            self.observe(0.99)
            count = self.source.score.call_count
            self.assertIsNone(self.observe(0.99, state))
            self.assertEqual(self.source.score.call_count, count)
            self.assertEqual(self.monitor.high_count, 0)

    def test_repeated_model_errors_abort_and_recovery_resets_counter(self):
        self.source.score.side_effect = requests.Timeout()
        self.assertIsNone(self.observe(0))
        self.assertIsNone(self.observe(0))
        self.source.score.side_effect = None
        self.assertIsNone(self.observe(0))
        self.assertEqual(self.monitor.error_count, 0)
        self.source.score.side_effect = requests.Timeout()
        self.assertIsNone(self.observe(0))
        self.assertIsNone(self.observe(0))
        self.assertIn("unavailable", self.observe(0))

    def test_slow_inference_has_no_backlog(self):
        def infer():
            self.clock.sleep(12)
            return 0.1
        self.source.score.side_effect = infer
        self.monitor.observe("PRINTING")
        self.assertEqual(self.monitor.next_sample, 12)
        self.assertEqual(self.source.score.call_count, 1)

    def test_reset_for_new_cycle(self):
        self.observe(0.99)
        self.monitor.reset()
        self.assertEqual(self.monitor.high_count, 0)
        self.assertIsNone(self.monitor.next_sample)

    def test_invalid_settings_and_scores(self):
        for value in (-1, 2, True, "0.8", None, math.inf, math.nan):
            with self.assertRaises(ValueError):
                validate_score(value)
        for config in ({"threshold": math.nan}, {"interval_seconds": 0},
                       {"consecutive_frames": 0}, {"max_errors": True},
                       {"start_delay_seconds": -1}):
            with self.assertRaises(ValueError):
                FailurePolicy(**config)

    def test_client_rejects_cached_response_and_timeout(self):
        client = FailureDetectorClient("http://pi")
        with patch("printer.failure_monitor.requests.post") as post:
            post.return_value.json.return_value = {"score": 0.99, "request_id": "stale"}
            with self.assertRaises(ValueError):
                client.score()
            post.side_effect = requests.Timeout()
            with self.assertRaises(requests.Timeout):
                client.score()
            self.assertEqual(post.call_count, 2)

    def test_client_saves_scored_frame_and_clears_previous_run(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "failure_old.jpg").write_bytes(b"old")
            (folder / "keep.txt").write_text("keep")
            client = FailureDetectorClient("http://pi", image_directory=folder)
            self.assertFalse((folder / "failure_old.jpg").exists())
            self.assertTrue((folder / "keep.txt").exists())
            archive = folder / "persistent"
            archive.mkdir()
            client.archive_directory = archive
            def respond(*args, **kwargs):
                self.assertTrue(kwargs["json"]["include_image"])
                return Mock(json=lambda: {
                    "request_id": kwargs["json"]["request_id"], "score": 0.75,
                    "image_base64": base64.b64encode(b"exact scored frame").decode("ascii"),
                })
            with patch("printer.failure_monitor.requests.post", side_effect=respond):
                self.assertEqual(client.score(), 0.75)
                self.assertEqual(client.score(), 0.75)
            images = list(folder.glob("failure_*_score_0.75_*.jpg"))
            self.assertEqual(len(images), 2)
            self.assertTrue(all(image.read_bytes() == b"exact scored frame" for image in images))
            self.assertEqual({p.name: p.read_bytes() for p in archive.iterdir()},
                             {p.name: p.read_bytes() for p in images})
            FailureDetectorClient("http://pi", image_directory=folder)
            self.assertEqual(list(folder.glob("*.jpg")), [])
            self.assertEqual(len(list(archive.iterdir())), 2)

    def test_snapshot_problem_does_not_discard_valid_failure_score(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FailureDetectorClient("http://pi", image_directory=Path(directory))
            with patch("printer.failure_monitor.requests.post") as post:
                post.return_value.json.side_effect = lambda: {
                    "request_id": post.call_args.kwargs["json"]["request_id"],
                    "score": 0.99, "image_base64": "invalid!",
                }
                self.assertEqual(client.score(), 0.99)
                self.assertEqual(list(Path(directory).iterdir()), [])


class PrintCancellationTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.service = PrusaLinkService("printer", "test", session=self.session)

    def status(self, job=42, state="PRINTING"):
        self.session.get.return_value.json.return_value = {"job": {"id": job}, "printer": {"state": state}}

    def test_cancel_uses_pinned_job_id(self):
        self.status()
        self.session.delete.return_value.status_code = 204
        self.assertTrue(self.service.cancel_print_job(42))
        self.session.delete.assert_called_once_with("http://printer/api/v1/job/42", timeout=10)

    def test_different_finished_or_missing_job_never_cancelled(self):
        for job, state in ((43, "PRINTING"), (None, "PRINTING"), (42, "FINISHED")):
            self.status(job, state)
            self.assertFalse(self.service.cancel_print_job(42))
        self.session.delete.assert_not_called()

    def test_cancel_failure_not_reported_as_success(self):
        self.status()
        self.session.delete.return_value.status_code = 409
        self.assertFalse(self.service.cancel_print_job(42))
        self.session.delete.side_effect = requests.Timeout()
        self.assertFalse(self.service.cancel_print_job(42))


class MonitoredCycleTests(unittest.TestCase):
    def test_transient_missing_job_id_is_retried_without_cancelling(self):
        self.source.score.return_value = 0.1
        self.printer.get_printer_state.side_effect = ["PRINTING", "PRINTING", "FINISHED"]
        self.printer.get_current_job_id.side_effect = [None, 42]
        self.assertEqual(self.orchestrator.wait_until_print_finished(), ("PRINTING", "FINISHED"))
        self.assertEqual(self.printer.get_current_job_id.call_count, 2)
        self.source.score.assert_called_once()
        self.printer.cancel_print_job.assert_not_called()

    def test_repeated_missing_job_id_aborts_before_scoring(self):
        self.printer.get_printer_state.return_value = "PRINTING"
        self.printer.get_current_job_id.return_value = None
        with self.assertRaisesRegex(CycleExecutionError, "repeated attempts"):
            self.orchestrator.wait_until_print_finished()
        self.source.score.assert_not_called()
        self.printer.cancel_print_job.assert_not_called()

    def setUp(self):
        self.clock = Clock()
        self.source = Mock()
        self.source.score.return_value = 0.99
        self.printer = Mock()
        self.printer.get_current_job_id.return_value = 42
        self.printer.cancel_print_job.return_value = True
        self.robot = Mock()
        self.recorder = Mock()
        self.orchestrator = PrintOrchestrator(
            Mock(), self.printer, self.robot, Mock(), self.recorder,
            failure_monitor=FailureMonitor(self.source, FailurePolicy(start_delay_seconds=0), self.clock),
            monotonic=self.clock, sleep=self.clock.sleep,
        )

    def test_alarm_stops_job_then_aborts_cycle(self):
        self.printer.get_printer_state.side_effect = ["PRINTING"] * 3 + ["STOPPED"]
        with self.assertRaisesRegex(CycleExecutionError, "job 42 stopped"):
            self.orchestrator.wait_until_print_finished()
        self.printer.cancel_print_job.assert_called_once_with(42)
        self.robot.assert_not_called()

    def test_finished_before_alarm_never_cancelled(self):
        self.printer.get_printer_state.side_effect = ["PRINTING", "FINISHED"]
        self.assertEqual(self.orchestrator.wait_until_print_finished(), ("PRINTING", "FINISHED"))
        self.printer.cancel_print_job.assert_not_called()

    def test_failed_cancel_aborts_without_handling(self):
        self.printer.get_printer_state.return_value = "PRINTING"
        self.printer.cancel_print_job.return_value = False
        with self.assertRaisesRegex(CycleExecutionError, "cancellation unconfirmed"):
            self.orchestrator.wait_until_print_finished()
        self.robot.assert_not_called()

    def test_replacement_job_aborts_without_cancelling(self):
        self.printer.get_printer_state.return_value = "PRINTING"
        self.printer.get_current_job_id.side_effect = [42, 43]
        with self.assertRaisesRegex(CycleExecutionError, "job changed"):
            self.orchestrator.wait_until_print_finished()
        self.printer.cancel_print_job.assert_not_called()

    def test_full_cycle_alarm_recorded_without_postprint_handling(self):
        self.printer.get_printer_state.side_effect = ["PRINTING"] * 3 + ["STOPPED"]
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "profile.ini"
            p.write_text("test")
            with patch.object(self.orchestrator, "run_preflight"), patch.object(self.orchestrator, "_prepare_qs_before_print_wait") as prepare:
                with self.assertRaisesRegex(CycleExecutionError, "Spaghetti"):
                    self.orchestrator.run_single_print_cycle(CycleRequest(p, p, Path(directory)/"out.gcode"))
            prepare.assert_called_once()
        self.robot.assert_not_called()
        self.orchestrator.quality_station.measure.assert_not_called()
        self.assertEqual(self.recorder.record.call_args.args[0].status.value, "failed")


class FailureApiTests(unittest.TestCase):
    def test_response_image_is_the_scored_frame_and_pi_temp_file_is_deleted(self):
        scorer = Mock()
        scorer.score.return_value = 0.75
        def capture(device, width, height, output):
            output.write_bytes(b"scored jpeg")
        with patch.object(failure_api, "_camera_settings", return_value=(Path("/dev/side"), 640, 480, None)), patch.object(failure_api, "_get_scorer", return_value=scorer), patch.object(failure_api, "_capture", side_effect=capture):
            sample = failure_api._sample(include_image=True)
        self.assertEqual(base64.b64decode(sample["image_base64"]), b"scored jpeg")
        self.assertEqual(sample["score"], 0.75)
        self.assertFalse(scorer.score.call_args.args[0].exists())

    def test_capture_uses_side_camera_warmup_and_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)/"frame.jpg"
            def capture(command, **kwargs):
                self.assertEqual(command[command.index("-i")+1], "/dev/side-camera")
                self.assertEqual(command[command.index("-vf")+1], r"select=gte(n\,30)")
                self.assertEqual(kwargs["timeout"], 15)
                output.write_bytes(b"jpeg")
            with patch.dict("os.environ", {"FAILURE_CAMERA_WARMUP_FRAMES": "30"}), patch.object(failure_api.subprocess, "run", side_effect=capture):
                failure_api._capture(Path("/dev/side-camera"), 640, 480, output)

    def test_model_score_and_roi_are_checked_and_timed(self):
        scorer = Mock()
        scorer.score.return_value = 0.75
        with patch.object(failure_api, "_camera_settings", return_value=(Path("/dev/side"), 640, 480, (10, 20, 100, 80))), patch.object(failure_api, "_get_scorer", return_value=scorer), patch.object(failure_api, "_capture"):
            result = failure_api._sample()
            self.assertEqual(result["score"], 0.75)
            self.assertEqual(scorer.score.call_args.kwargs["roi"], (10, 20, 100, 80))
            self.assertGreaterEqual(result["inference_seconds"], 0)
            scorer.score.return_value = float("nan")
            with self.assertRaises(ValueError):
                failure_api._sample()

    def test_top_camera_alias_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            top = Path(directory)/"video0"
            top.touch()
            side = Path(directory)/"alias"
            side.symlink_to(top)
            with patch.dict("os.environ", {"FAILURE_CAMERA_DEVICE": str(side), "CAMERA_DEVICE_PATH": str(top)}):
                with self.assertRaisesRegex(ValueError, "top camera"):
                    failure_api._camera_settings()

    def test_roi_bounds(self):
        with tempfile.NamedTemporaryFile() as camera:
            with patch.dict("os.environ", {"FAILURE_CAMERA_DEVICE": camera.name, "FAILURE_CAMERA_WIDTH": "640", "FAILURE_CAMERA_HEIGHT": "480", "FAILURE_ROI": "600,0,100,100"}):
                with self.assertRaisesRegex(ValueError, "ROI outside"):
                    failure_api._camera_settings()

    def test_no_adapter_reports_unavailable(self):
        with patch.dict("os.environ", {"FAILURE_SCORER_FACTORY": ""}), patch.object(failure_api, "_scorer", None):
            with self.assertRaisesRegex(ValueError, "not configured"):
                failure_api._get_scorer()

    def test_no_overlapping_inference(self):
        with failure_api._lock, patch.object(failure_api, "_sample") as sample:
            with self.assertRaises(HTTPException) as caught:
                failure_api.score(failure_api.SampleRequest(request_id="a"*32))
        self.assertEqual(caught.exception.status_code, 409)
        sample.assert_not_called()

    def test_fresh_sample_echoes_id_and_errors_propagate(self):
        request = failure_api.SampleRequest(request_id="b"*32)
        with patch.object(failure_api, "_sample", return_value={"score": 0.4}) as sample:
            self.assertEqual(failure_api.score(request)["request_id"], request.request_id)
            sample.side_effect = RuntimeError("camera disconnected")
            with self.assertRaises(HTTPException):
                failure_api.score(request)
        self.assertFalse(failure_api._lock.locked())

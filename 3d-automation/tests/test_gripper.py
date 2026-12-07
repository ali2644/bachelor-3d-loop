import os
import unittest
from unittest.mock import Mock, patch
from contextlib import contextmanager

import requests
from fastapi import HTTPException

from qs import gripper_api
from robot.gripper_client import GripperClient
from robot.robot_service import RobotService


class GripperTest(unittest.TestCase):
    def test_hold_status_reads_transmitter_instead_of_only_hold_flag(self):
        gpio = Mock()
        with patch.object(gripper_api, "_hold", (gpio, 7)):
            gpio.tx_busy.return_value = 1
            self.assertTrue(gripper_api.hold_status()["pwm_active"])
            gpio.tx_busy.return_value = 0
            self.assertFalse(gripper_api.hold_status()["pwm_active"])
        with patch.object(gripper_api, "_hold", None):
            self.assertFalse(gripper_api.hold_status()["pwm_active"])

    def test_lost_pwm_prevents_breakoff_and_releases_hold(self):
        gripper = Mock()
        stopped = []
        @contextmanager
        def hold():
            try:
                yield
            finally:
                stopped.append(True)
        gripper.hold_closed = hold
        gripper.check_hold_active.side_effect = RuntimeError("PWM stopped")
        with patch("robot.robot_service.NiryoRobot"), patch("robot.robot_service.time.sleep"):
            service = RobotService(gripper=gripper)
            service.move_to = Mock()
            with self.assertRaisesRegex(RuntimeError, "PWM stopped"):
                service.transfer_part_from_printer_to_qs()
        from robot.robot_positions import PRINTER_BREAK_OFF_1
        self.assertNotIn(((PRINTER_BREAK_OFF_1,), {}), service.move_to.call_args_list)
        self.assertEqual(stopped, [True])

    def test_qs_preparation_closes_and_settles_before_first_movement(self):
        events = []
        gripper = Mock()
        gripper.close.side_effect = lambda: events.append("close")
        with patch("robot.robot_service.NiryoRobot"), patch(
            "robot.robot_service.time.sleep",
            side_effect=lambda seconds: events.append(("wait", seconds)),
        ):
            service = RobotService(gripper=gripper)
            service.move_to = lambda position: events.append(position.name)
            service.complete_part_handling_after_measurement()
        self.assertEqual(events[:3], ["close", ("wait", 1.0), "QS_SAFE"])
        gripper.open.assert_not_called()

    def test_hold_keeps_pwm_until_explicit_release_and_blocks_other_moves(self):
        gpio = Mock()
        gpio.gpio_read.return_value = 0
        with patch.object(gripper_api, "_lgpio", return_value=gpio):
            try:
                self.assertTrue(gripper_api.hold_close()["pwm_active"])
                gpio.tx_servo.assert_called_once_with(
                    gpio.gpiochip_open.return_value, 18, 1500, 50, 0, 0
                )
                gpio.gpiochip_close.assert_not_called()
                for command in (gripper_api.hold_close, lambda: gripper_api.move("open")):
                    with self.assertRaises(HTTPException) as caught:
                        command()
                    self.assertEqual(caught.exception.status_code, 409)
            finally:
                result = gripper_api.release_hold()
            self.assertFalse(result["pwm_active"])
            gpio.gpiochip_close.assert_called_once()
            gripper_api.release_hold()  # Stopping twice is harmless.
            gpio.gpiochip_close.assert_called_once()

    def test_hold_start_failure_releases_gpio(self):
        gpio = Mock()
        gpio.gpio_read.return_value = 0
        gpio.tx_servo.side_effect = RuntimeError("PWM failed")
        with patch.object(gripper_api, "_lgpio", return_value=gpio):
            with self.assertRaises(HTTPException):
                gripper_api.hold_close()
        self.assertIsNone(gripper_api._hold)
        gpio.gpiochip_close.assert_called_once()
        self.assertFalse(gripper_api._lock.locked())

    def test_client_releases_hold_after_success_error_and_start_timeout(self):
        for failure in (None, "movement", "start"):
            with self.subTest(failure=failure):
                client = GripperClient("http://pi:8000")
                calls = []

                def request(method, path, expected):
                    calls.append(path)
                    if failure == "start" and path.endswith("hold-close"):
                        raise RuntimeError("timeout")

                with patch.object(client, "_request", side_effect=request):
                    if failure:
                        with self.assertRaises(RuntimeError):
                            with client.hold_closed():
                                if failure == "movement":
                                    raise RuntimeError("robot stopped")
                                self.fail("Movement must not start after failed hold")
                    else:
                        with client.hold_closed():
                            self.assertEqual(calls, ["/gripper/hold-close"])
                self.assertEqual(calls, ["/gripper/hold-close", "/gripper/release-hold"])

    def test_stop_failure_is_reported(self):
        client = GripperClient("http://pi:8000")
        with patch.object(client, "_request", side_effect=[None, RuntimeError("offline")]):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                with client.hold_closed():
                    pass

    def test_pick_settles_and_transport_stays_inside_hold(self):
        from robot.robot_positions import PRINTER_BREAK_OFF_1, PRINTER_BREAK_OFF

        for fail_movement in (False, True):
            with self.subTest(fail_movement=fail_movement):
                events = []

                @contextmanager
                def hold():
                    events.append("hold-start")
                    try:
                        yield
                    finally:
                        events.append("hold-stop")

                def move(position):
                    events.append(position.name)
                    if fail_movement and position == PRINTER_BREAK_OFF:
                        raise RuntimeError("motion failed")

                gripper = Mock()
                gripper.hold_closed = hold
                with patch("robot.robot_service.NiryoRobot"), patch(
                    "robot.robot_service.time.sleep",
                    side_effect=lambda seconds: events.append(("wait", seconds)),
                ):
                    service = RobotService(gripper=gripper)
                    service.move_to = move
                    if fail_movement:
                        with self.assertRaises(RuntimeError):
                            service.transfer_part_from_printer_to_qs()
                    else:
                        service.transfer_part_from_printer_to_qs()
                start = events.index("hold-start")
                expected = [
                    "hold-start", ("wait", 1.5), PRINTER_BREAK_OFF_1.name,
                    PRINTER_BREAK_OFF.name,
                ]
                if not fail_movement:
                    expected.extend([
                        "PRINTER_OUTSIDE", "TRANSFER_CLEARANCE", "QS_SAFE",
                        "QS_PART_RELEASE",
                    ])
                expected.append("hold-stop")
                self.assertEqual(events[start:start + len(expected)], expected)
                # Only the initial/final compact-tool closes use finite pulses.
                self.assertEqual(gripper.close.call_count, 1 if fail_movement else 2)
                if fail_movement:
                    self.assertNotIn("PRINTER_OUTSIDE", events)

    def test_finite_pulses_and_low_cleanup(self):
        gpio = Mock()
        gpio.gpio_read.return_value = 0
        with patch.object(gripper_api, "_lgpio", return_value=gpio), patch.object(gripper_api.time, "sleep") as sleep:
            result = gripper_api.move("close")
        gpio.tx_servo.assert_called_once_with(gpio.gpiochip_open.return_value, 18, 1500, 50, 0, 75)
        sleep.assert_called_once_with(1.7)
        self.assertEqual(gpio.gpio_claim_output.call_count, 2)
        gpio.gpiochip_close.assert_called_once()
        self.assertFalse(result["pwm_active"])

    def test_open_keeps_short_pulse_duration(self):
        gpio = Mock()
        gpio.gpio_read.return_value = 0
        with patch.object(gripper_api, "_lgpio", return_value=gpio), patch.object(gripper_api.time, "sleep") as sleep:
            gripper_api.move("open")
        gpio.tx_servo.assert_called_once_with(gpio.gpiochip_open.return_value, 18, 1760, 50, 0, 25)
        sleep.assert_called_once_with(0.7)

    def test_failure_still_cleans_up_and_does_not_report_success(self):
        gpio = Mock()
        gpio.gpio_read.return_value = 0
        gpio.tx_servo.side_effect = RuntimeError("PWM failure")
        with patch.object(gripper_api, "_lgpio", return_value=gpio):
            with self.assertRaises(HTTPException) as caught:
                gripper_api.move("open")
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(gpio.gpio_claim_output.call_count, 2)
        gpio.gpiochip_close.assert_called_once()
        self.assertFalse(gripper_api._lock.locked())

    def test_busy_pin_is_not_reclaimed(self):
        gpio = Mock()
        gpio.gpio_claim_output.side_effect = RuntimeError("busy")
        with patch.object(gripper_api, "_lgpio", return_value=gpio):
            with self.assertRaises(HTTPException):
                gripper_api.move("close")
        gpio.tx_servo.assert_not_called()
        gpio.gpio_free.assert_not_called()
        gpio.gpiochip_close.assert_called_once()

    def test_health_does_not_move(self):
        gpio = Mock()
        with patch.object(gripper_api, "_lgpio", return_value=gpio):
            self.assertEqual(gripper_api.health()["status"], "ok")
        gpio.gpio_claim_output.assert_not_called()
        gpio.tx_servo.assert_not_called()

    def test_concurrent_command_rejected(self):
        with gripper_api._lock, patch.object(gripper_api, "pulse_gripper") as pulse:
            with self.assertRaises(HTTPException) as caught:
                gripper_api.move("open")
        self.assertEqual(caught.exception.status_code, 409)
        pulse.assert_not_called()

    def test_client_uses_qs_url_and_calibration(self):
        with patch.dict(os.environ, {"QS_BASE_URL": "http://pi:8000/"}, clear=True), patch("robot.gripper_client.requests.request") as request:
            client = GripperClient()
            for action, pulse in (("open", 1760), ("close", 1500)):
                request.return_value.json.return_value = {
                    "status": "completed", "action": action,
                    "pulse_us": pulse, "pwm_active": False,
                }
                getattr(client, action)()
                request.assert_called_with("POST", f"http://pi:8000/gripper/{action}", timeout=5)

    def test_timeout_not_retried(self):
        with patch("robot.gripper_client.requests.request", side_effect=requests.Timeout) as request:
            with self.assertRaises(RuntimeError):
                GripperClient("http://pi:8000").close()
        request.assert_called_once()

    def test_invalid_response_rejected(self):
        with patch("robot.gripper_client.requests.request") as request:
            request.return_value.json.return_value = {"status": "completed"}
            with self.assertRaises(RuntimeError):
                GripperClient("http://pi:8000").open()

    def test_robot_routes_gripper_commands_to_pi_and_checks_before_calibration(self):
        gripper = Mock()
        with patch("robot.robot_service.NiryoRobot") as niryo:
            service = RobotService(gripper=gripper)
            service.open_gripper(max_torque_percentage=30)
            service.close_gripper(hold_torque_percentage=70)
            gripper.open.assert_called_once()
            gripper.close.assert_called_once()
            niryo.return_value.open_gripper.assert_not_called()
            niryo.return_value.close_gripper.assert_not_called()
            gripper.health.side_effect = RuntimeError("offline")
            with self.assertRaises(RuntimeError):
                service.initialize()
            niryo.return_value.calibrate_auto.assert_not_called()
            niryo.return_value.update_tool.assert_not_called()


if __name__ == "__main__":
    unittest.main()

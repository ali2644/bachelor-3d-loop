import ast
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pyniryo import JointsPosition

from robot.position_editor import POSITIONS_PATH, save_joint_values
from robot.robot_service import RobotService


class PositionEditorTest(unittest.TestCase):
    def test_updates_only_selected_joints_in_real_source(self):
        original = POSITIONS_PATH.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "robot_positions.py"
            path.write_bytes(original)
            save_joint_values("QS_ALIGNMENT_RETREAT", range(6), path=path)
            namespace = {"__name__": "robot.robot_positions"}
            exec(compile(path.read_bytes(), str(path), "exec"), namespace)
            self.assertEqual(namespace["QS_ALIGNMENT_RETREAT"].joints, tuple(range(6)))
            before = ast.parse(original)
            after = ast.parse(path.read_bytes())
            for tree in (before, after):
                for node in tree.body:
                    if isinstance(node, ast.AnnAssign) and node.target.id == "QS_ALIGNMENT_RETREAT":
                        node.value.keywords = [kw for kw in node.value.keywords if kw.arg != "joints"]
            self.assertEqual(ast.dump(before), ast.dump(after))
            self.assertIn("#joints=", path.read_text())

    def test_invalid_values_names_and_alias_leave_file_unchanged(self):
        original = POSITIONS_PATH.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "robot_positions.py"
            path.write_bytes(original)
            for name, values in (
                ("HOME", [1, 2]),
                ("HOME", [float("nan")] * 6),
                ("HOME", [float("inf")] * 6),
                ("TYPO", range(6)),
                ("TRANSFER_CLEARANCE", range(6)),
            ):
                with self.subTest(name=name, values=values):
                    with self.assertRaises(ValueError):
                        save_joint_values(name, values, path=path)
                    self.assertEqual(path.read_bytes(), original)

    def test_service_only_reads_joints_and_saves(self):
        with patch("robot.robot_service.NiryoRobot") as robot_class:
            robot = robot_class.return_value
            robot.get_joints.return_value = JointsPosition(1, 2, 3, 4, 5, 6)
            gripper = Mock()
            with patch("robot.position_editor.save_joint_values") as save:
                with RobotService(gripper=gripper) as service:
                    service.save_current_position("PRINTER_PICK")
                save.assert_called_once_with("PRINTER_PICK", robot.get_joints.return_value)
            self.assertEqual([call[0] for call in robot.mock_calls], ["get_joints", "close_connection"])
            self.assertEqual(gripper.mock_calls, [])

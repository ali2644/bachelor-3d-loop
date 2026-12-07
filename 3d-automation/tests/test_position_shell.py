import curses
import unittest
from unittest.mock import Mock, patch

from robot import position_shell


class PositionShellTest(unittest.TestCase):
    def run_keys(self, keys, save_error=None):
        screen = Mock()
        screen.getch.side_effect = keys
        service = Mock()
        service.get_current_joints.return_value = tuple(range(6))
        with (
            patch.object(position_shell, "_draw") as draw,
            patch.object(position_shell.curses, "curs_set"),
            patch.object(position_shell, "save_joint_values", side_effect=save_error) as save,
        ):
            position_shell._run(screen, service)
        return service, save, draw

    def test_navigation_does_not_contact_robot_and_stops_at_boundaries(self):
        count = len(position_shell.editable_positions())
        service, save, draw = self.run_keys(
            [curses.KEY_LEFT] + [curses.KEY_RIGHT] * count
            + [curses.KEY_LEFT, ord("q")]
        )
        self.assertEqual(service.mock_calls, [])
        save.assert_not_called()
        self.assertIn(f"Position {count - 1}/{count}:", draw.call_args.args[1][3])

    def test_enter_saves_selected_position_and_updates_display(self):
        service, save, draw = self.run_keys([curses.KEY_RIGHT, 10, ord("q")])
        save.assert_called_once_with("PRINTER_SAFE", tuple(range(6)))
        self.assertEqual([call[0] for call in service.mock_calls], ["get_current_joints"])
        self.assertIn("PRINTER_SAFE gespeichert", draw.call_args.args[1][5])
        self.assertIn("0.000000, 1.000000", draw.call_args.args[1][8])

    def test_save_error_keeps_shell_open_and_values_unchanged(self):
        _, _, draw = self.run_keys([10, ord("q")], OSError("read only"))
        self.assertIn("Nicht gespeichert: read only", draw.call_args.args[1][5])
        self.assertEqual(draw.call_args_list[0].args[1][8], draw.call_args.args[1][8])

    def test_includes_retreat_and_skips_alias(self):
        names = [position.name for position in position_shell.editable_positions()]
        self.assertIn("QS_ALIGNMENT_RETREAT", names)
        self.assertNotIn("TRANSFER_CLEARANCE", names)

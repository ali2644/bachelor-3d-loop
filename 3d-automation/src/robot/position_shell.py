"""Terminal UI for teaching existing waypoints without moving the robot."""
from __future__ import annotations

import ast
import curses
import sys
import textwrap
from dataclasses import replace
from typing import TYPE_CHECKING

from pyniryo import NiryoRobotException

from robot import robot_positions
from robot.position_editor import POSITIONS_PATH, save_joint_values

if TYPE_CHECKING:
    from robot.robot_service import RobotService


def editable_positions() -> list[robot_positions.RobotPosition]:
    """Include every concrete position in source order, skipping aliases."""
    tree = ast.parse(POSITIONS_PATH.read_bytes())
    return [
        getattr(robot_positions, node.target.id)
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "RobotPosition"
    ]


def _draw(screen, lines: list[str]) -> None:
    screen.erase()
    height, width = screen.getmaxyx()
    row = 0
    for line in lines:
        for part in textwrap.wrap(line, max(1, width - 1)) or [""]:
            if row >= height - 1:
                break
            try:
                screen.addstr(row, 0, part)
            except curses.error:
                pass  # A terminal resize may race with drawing.
            row += 1
    screen.refresh()


def _run(screen, service: RobotService) -> None:
    screen.keypad(True)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    positions = editable_positions()
    if not positions:
        raise ValueError("Keine editierbaren Roboterpositionen gefunden.")
    index = 0
    status = "Arm in die gewünschte Stellung bringen, dann Enter drücken."
    saved: set[str] = set()
    while True:
        position = positions[index]
        _draw(screen, [
            "Roboterpositionen einlernen (nur auslesen und speichern)",
            "←/↑ zurück | →/↓ weiter | Enter speichern | q beenden",
            "",
            f"Position {index + 1}/{len(positions)}: {position.name}",
            f"Station: {position.station.value}",
            status,
            "",
            "Gespeicherte Gelenkwerte (rad):",
            ", ".join(f"{value:.6f}" for value in position.joints),
            "",
            position.purpose,
            position.movement_note,
            "",
            f"In dieser Sitzung gespeichert: {len(saved)} Position(en).",
            "Neue Werte gelten für die Automatisierung nach einem Neustart.",
            "TRANSFER_CLEARANCE übernimmt HOME und wird übersprungen.",
        ])
        key = screen.getch()
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (curses.KEY_LEFT, curses.KEY_UP, curses.KEY_RIGHT, curses.KEY_DOWN):
            step = -1 if key in (curses.KEY_LEFT, curses.KEY_UP) else 1
            index = max(0, min(len(positions) - 1, index + step))
            status = "Arm in die gewünschte Stellung bringen, dann Enter drücken."
        elif key in (10, 13, curses.KEY_ENTER):
            try:
                joints = tuple(service.get_current_joints())
                save_joint_values(position.name, joints)
            except (OSError, ValueError, NiryoRobotException) as error:
                status = f"Nicht gespeichert: {error}"
            else:
                positions[index] = replace(position, joints=joints)
                saved.add(position.name)
                status = f"{position.name} gespeichert. Mit → zur nächsten Position."


def run_position_shell(service: RobotService) -> None:
    """Restore terminal settings on exit, including Ctrl+C and errors."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("--interactive benötigt ein interaktives Terminal.")
    try:
        curses.wrapper(_run, service)
    except KeyboardInterrupt:
        pass

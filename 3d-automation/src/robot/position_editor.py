"""Update taught joint values while preserving position documentation."""
from __future__ import annotations

import ast
import math
import os
import tempfile
from pathlib import Path
from typing import Iterable


POSITIONS_PATH = Path(__file__).with_name("robot_positions.py")


def save_joint_values(
    name: str,
    joints: Iterable[float],
    *,
    path: Path = POSITIONS_PATH,
) -> None:
    """Replace only the named waypoint's joints; changes apply on restart."""
    values = tuple(float(value) for value in joints)
    if len(values) != 6 or not all(math.isfinite(value) for value in values):
        raise ValueError("Exactly six finite joint values are required.")

    source = path.read_bytes()
    tree = ast.parse(source)
    for node in tree.body:
        if not (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and isinstance(node.value, ast.Call)
        ):
            continue
        call = node.value
        if isinstance(call.func, ast.Attribute) and call.func.attr == "alias":
            raise ValueError(
                f"{name} shares its joints with {ast.unparse(call.func.value)}. "
                "Save that original position instead."
            )
        if not isinstance(call.func, ast.Name) or call.func.id != "RobotPosition":
            break
        joint_node = next(
            (keyword.value for keyword in call.keywords if keyword.arg == "joints"),
            None,
        )
        if joint_node is None:
            break
        # AST column offsets count UTF-8 bytes, including in German comments.
        lines = source.splitlines(keepends=True)
        start = sum(map(len, lines[:joint_node.lineno - 1])) + joint_node.col_offset
        end = sum(map(len, lines[:joint_node.end_lineno - 1])) + joint_node.end_col_offset
        updated = source[:start] + repr(values).encode("ascii") + source[end:]
        ast.parse(updated)
        # Replace atomically so an interrupted write cannot truncate the file.
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(updated)
            temporary_path.chmod(path.stat().st_mode)
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return
    raise ValueError(f"Unknown editable robot position: {name}")

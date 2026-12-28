"""Three-point touch calibration, stored as a libinput calibration matrix.

A matrix (a, b, c, d, e, f) corrects a reported position: x' = a*x + b*y + c and y' = d*x + e*y + f.
All positions are fractions of the screen, from 0 at the top left to 1 at the bottom right.
Which monitor a panel belongs to is a separate setting, see DisplayPlugin.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
from typing import Any, Sequence

from .models import check_touch_device
from .os_commands import OsCommands

Matrix = tuple[float, float, float, float, float, float]

IDENTITY: Matrix = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
# Positions of the three targets that the technician touches.
TARGETS = ((0.1, 0.1), (0.9, 0.5), (0.5, 0.9))
# A corrected screen corner may be this far from a real corner. Rotated and mirrored panels are valid.
CORNER_TOLERANCE = 0.25
MIN_AREA = 0.25
X_PROPERTY = "libinput Calibration Matrix"


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def check_matrix(values: Sequence[float]) -> Matrix:
    """Return the matrix, or raise ValueError if it is not a plausible correction."""
    if len(values) != 6 or not all(_is_number(value) for value in values):
        raise ValueError("A calibration matrix has 6 finite numbers.")
    a, b, c, d, e, f = (float(value) for value in values)
    corners = ((c, f), (a + c, d + f), (b + c, e + f))
    misplaced = any(min(abs(v), abs(v - 1)) > CORNER_TOLERANCE for corner in corners for v in corner)
    if misplaced or abs(a * e - b * d) < MIN_AREA:
        raise ValueError("The calibration is not plausible. Reset it, then touch each target exactly.")
    return a, b, c, d, e, f


def calibration_matrix(points: Any) -> Matrix:
    """Return the correction that moves the three reported points onto TARGETS. Raises ValueError."""
    if not isinstance(points, list) or len(points) != len(TARGETS):
        raise ValueError("The calibration needs 3 points.")
    for point in points:
        if not isinstance(point, list) or len(point) != 2 or not all(_is_number(value) for value in point):
            raise ValueError("Each point must be two finite numbers.")
        if not all(0 < value < 1 for value in point):  # The panel cuts off positions at its edge.
            raise ValueError("A touch was at the edge of the screen. Reset the calibration and try again.")
    (x1, y1), (x2, y2), (x3, y3) = points
    det = (x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)
    if abs(det) < 0.05:
        raise ValueError("The three touches are too close together or in one line. Try again.")

    def solve(t1: float, t2: float, t3: float) -> tuple[float, float, float]:
        p = ((t2 - t1) * (y3 - y1) - (t3 - t1) * (y2 - y1)) / det
        q = ((x2 - x1) * (t3 - t1) - (x3 - x1) * (t2 - t1)) / det
        return p, q, t1 - p * x1 - q * y1

    return check_matrix((*solve(*(t[0] for t in TARGETS)), *solve(*(t[1] for t in TARGETS))))


def _text(matrix: Matrix) -> list[str]:
    # Fixed notation: argparse would read a value such as -1e-05 as an option.
    # Adding 0.0 turns a negative zero into zero.
    return [f"{round(value, 6) + 0.0:.6f}" for value in matrix]


def calibration_command(device: str, matrix: Matrix) -> str:
    """Return the command that applies the matrix on the machine with the touch screen."""
    check_touch_device(device)
    return shlex.join(
        ["meridian-pos", "touch-calibrate", "--device", device, "--apply-os", "--matrix", *_text(check_matrix(matrix))]
    )


def apply_calibration(commands: OsCommands, device: str, matrix: Sequence[float]) -> str:
    """Set the matrix in the running X session and in a udev rule. Returns a summary.

    A dry run only describes the change. Raises ValueError for bad input and RuntimeError if a command fails.
    """
    check_touch_device(device)
    values = _text(check_matrix(matrix))
    kernel_name = device.removeprefix("pointer:")
    file_name = re.sub(r"[^a-z0-9]+", "-", kernel_name.lower()).strip("-") or "default"
    if commands.is_windows:
        target = commands.windows_touch_dir / f"meridian-touch-{file_name}.json"
        payload = json.dumps({"device": kernel_name, "matrix": [float(v) for v in values]}, indent=2) + "\n"
        if not commands.apply:
            return f"Dry run, nothing changed. Would write {target}"
        commands.windows_touch_dir.mkdir(parents=True, exist_ok=True)
        target.write_text(payload, encoding="utf-8")
        return f"Calibration saved in {target} (run tabcal.exe for Windows HID digitizer calibration if needed)"
    set_now = ["xinput", "set-prop", device, X_PROPERTY, *values, "0", "0", "1"]
    # xinput accepts a "pointer:" prefix that is not part of the device's own name.
    target = commands.udev_dir / f"99-meridian-touch-{file_name}.rules"
    rule = (
        f'ACTION!="remove", KERNEL=="event[0-9]*", ATTRS{{name}}=="{kernel_name}", '
        f'ENV{{LIBINPUT_CALIBRATION_MATRIX}}="{" ".join(values)}"\n'
    )
    if not commands.apply:
        return f"Dry run, nothing changed. Would run: {shlex.join(set_now)}\nWould write {target}: {rule.strip()}"
    in_x_session = bool(os.getenv("DISPLAY")) and not os.getenv("WAYLAND_DISPLAY")
    if in_x_session:
        commands.run(*set_now)
    target.write_text(rule, encoding="utf-8")
    target.chmod(0o644)
    commands.run("udevadm", "control", "--reload")
    if in_x_session:
        return f"Calibration set now and saved in {target}"
    return f"Calibration saved in {target}. No X session was found, so restart the machine to use it."

"""Guarded execution of operating-system commands for provisioning."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

COMMAND_TIMEOUT_SEC = 60

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _run(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SEC, check=False)


class OsCommands:
    """Runs commands only when apply is True. Plugins must check apply before any change."""

    def __init__(
        self,
        apply: bool = False,
        runner: Runner = _run,
        find_tool: Callable[[str], str | None] = shutil.which,
        netplan_dir: Path = Path("/etc/netplan"),
        udev_dir: Path = Path("/etc/udev/rules.d"),
    ) -> None:
        self.apply = apply
        self.netplan_dir = netplan_dir
        self.udev_dir = udev_dir
        self._runner = runner
        self._find_tool = find_tool

    @classmethod
    def for_this_machine(cls, apply: bool) -> "OsCommands":
        """Return real commands for a Linux root user, or a dry run. Raises PermissionError otherwise."""
        if apply and (sys.platform != "linux" or os.geteuid() != 0):
            raise PermissionError("Applying OS settings needs Linux and root.")
        return cls(apply=apply)

    def has(self, tool: str) -> bool:
        return self._find_tool(tool) is not None

    def succeeds(self, *argv: str) -> bool:
        """Run a command and return whether it exited with 0."""
        return self._runner(list(argv)).returncode == 0

    def run(self, *argv: str) -> str:
        """Run a command and return its output. Raises RuntimeError if it fails."""
        if not self.apply:
            raise RuntimeError("OS commands are disabled in a dry run.")
        result = self._runner(list(argv))
        if result.returncode != 0:
            raise RuntimeError(f"{argv[0]} failed: {(result.stderr or result.stdout).strip()[:200]}")
        return result.stdout

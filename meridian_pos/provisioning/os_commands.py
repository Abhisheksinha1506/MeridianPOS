"""Guarded execution of operating-system commands for provisioning."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

from ..core.windows_acl import is_administrators_only, read_sddl, system_tool

COMMAND_TIMEOUT_SEC = 60

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _run(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    if sys.platform == "win32":
        argv = [str(system_tool(argv[0])), *argv[1:]]
    return subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SEC, check=False)


def _find_tool(name: str) -> str | None:
    if sys.platform != "win32":
        return shutil.which(name)
    try:
        return str(system_tool(name))
    except FileNotFoundError:
        return None


def require_root_folder(folder: Path) -> None:
    """Raise PermissionError unless only root can change the folder and every folder above it.

    Root trusts the files in it. Anyone else who can write there could add a link or a forged run.
    A folder that does not exist yet is accepted if its existing parents are safe.
    """
    path = folder.absolute()
    if path.resolve() != path:
        raise PermissionError(f"{path} contains a link. Give the real folder.")
    for part in (path, *path.parents):
        try:
            status = part.lstat()
        except FileNotFoundError:
            continue
        if status.st_uid != 0 or status.st_mode & 0o022:
            raise PermissionError(f"Root cannot keep provisioning state in {path}: other users can change {part}.")


def require_administrators_folder(folder: Path) -> None:
    """Like require_root_folder, for Windows: only SYSTEM and Administrators may use the folder.

    For a folder that does not exist yet, the nearest existing parent counts. Parents above that are not
    checked, because ordinary users can add items to C:\\ProgramData but not replace the ones of others.
    """
    path = folder.absolute()
    if path.resolve() != path:
        raise PermissionError(f"{path} contains a link or a short name. Give the real folder.")
    existing = next(part for part in (path, *path.parents) if part.exists())
    if not is_administrators_only(read_sddl(existing)):
        raise PermissionError(f"Provisioning state cannot be kept in {path}: other users can use {existing}.")


class OsCommands:
    """Runs commands only when apply is True. Plugins must check apply before any change."""

    def __init__(
        self,
        apply: bool = False,
        runner: Runner = _run,
        find_tool: Callable[[str], str | None] = _find_tool,
        netplan_dir: Path = Path("/etc/netplan"),
        udev_dir: Path = Path("/etc/udev/rules.d"),
        platform: str | None = None,
        windows_touch_dir: Path | None = None,
    ) -> None:
        self.apply = apply
        self.netplan_dir = netplan_dir
        self.udev_dir = udev_dir
        self.platform = platform or sys.platform
        self.windows_touch_dir = windows_touch_dir or (
            Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "MeridianPOS" / "touch"
        )
        self._runner = runner
        self._find_tool = find_tool

    @property
    def is_windows(self) -> bool:
        return self.platform == "win32"

    @property
    def is_linux(self) -> bool:
        return self.platform.startswith("linux") and not self.is_android

    @property
    def is_android(self) -> bool:
        return self.platform == "android" or bool(os.environ.get("ANDROID_ROOT"))

    @classmethod
    def for_this_machine(cls, apply: bool) -> "OsCommands":
        """Return real commands for Linux (root) or Windows (Administrator), or a dry run.

        Raises PermissionError if apply is True without elevated privileges or on an unsupported OS.
        """
        if apply:
            if sys.platform == "android" or os.environ.get("ANDROID_ROOT"):
                raise PermissionError(
                    "Applying OS settings is not supported on Android; manage network and display in Android Settings or MDM."
                )
            if sys.platform == "win32":
                import ctypes

                try:
                    is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
                except Exception:
                    is_admin = False
                if not is_admin:
                    raise PermissionError("Applying OS settings on Windows needs Administrator privileges.")
            elif sys.platform.startswith("linux"):
                if os.geteuid() != 0:
                    raise PermissionError("Applying OS settings on Linux needs root.")
            else:
                raise PermissionError("Applying OS settings is only supported on Linux (root) and Windows (Administrator).")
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

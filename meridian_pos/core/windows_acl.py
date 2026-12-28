"""Private files on Windows, where the Unix mode bits say nothing about who can read a file."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
from pathlib import Path

ICACLS_TIMEOUT_SEC = 30

# Security identifiers, because account names differ between Windows languages.
_SYSTEM, _ADMINISTRATORS, _OWNER_RIGHTS = "S-1-5-18", "S-1-5-32-544", "S-1-3-4"
# The same accounts, also as the short names that Windows uses in SDDL.
_TRUSTED = frozenset({_SYSTEM, "SY", _ADMINISTRATORS, "BA", _OWNER_RIGHTS, "OW"})

_SID = r"(?:S-[0-9-]+|[A-Z]{2})"
_SDDL = re.compile(rf"O:(?P<owner>{_SID})(?:G:{_SID})?D:(?:P|AR|AI)*(?P<entries>(?:\([^()]*\))*)")

_SE_FILE_OBJECT = 1
_OWNER_AND_DACL = 0x1 | 0x4
_SDDL_REVISION_1 = 1


def restrict_to_owner(path: Path) -> None:
    """Let only SYSTEM, Administrators, and the file's owner use the file.

    Raises OSError if Windows refuses, or if other accounts still have access afterwards.
    """
    icacls = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe"
    grants = [f"*{sid}:F" for sid in (_SYSTEM, _ADMINISTRATORS, _OWNER_RIGHTS)]
    try:
        result = subprocess.run(
            [str(icacls), str(path), "/inheritance:r", "/grant:r", *grants],
            capture_output=True,
            text=True,
            timeout=ICACLS_TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"icacls did not finish for {path}.") from exc
    if result.returncode != 0:
        raise OSError(f"icacls failed for {path}: {(result.stderr or result.stdout).strip()[:200]}")
    if exposes_to_others(read_sddl(path)):
        raise OSError(f"{path} is still accessible to other users.")


def exposes_to_others(sddl: str) -> bool:
    """Return whether an account other than SYSTEM, Administrators, and the owner has any access.

    Anything that is not understood, including a missing access list, counts as exposed.
    """
    match = _SDDL.fullmatch(sddl)
    if match is None:
        return True
    trusted = _TRUSTED | {match["owner"]}
    for entry in re.findall(r"\(([^()]*)\)", match["entries"]):
        fields = entry.split(";")  # type; flags; rights; object; inherited object; account
        if fields[0] == "D":  # A deny entry gives nobody access.
            continue
        if fields[0] != "A" or len(fields) != 6 or fields[5] not in trusted:
            return True
    return False


def read_sddl(path: Path) -> str:
    """Return the file's owner and access list as SDDL text. Works on Windows only. Raises OSError."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    pointer = ctypes.POINTER(ctypes.c_void_p)
    get_info = advapi32.GetNamedSecurityInfoW
    get_info.argtypes = [
        ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32, pointer, pointer, pointer, pointer, pointer,
    ]
    get_info.restype = ctypes.c_uint32
    to_text = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW
    to_text.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, pointer, ctypes.c_void_p]
    to_text.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    descriptor, text = ctypes.c_void_p(), ctypes.c_void_p()
    error = get_info(
        str(path), _SE_FILE_OBJECT, _OWNER_AND_DACL, None, None, None, None, ctypes.byref(descriptor)
    )
    if error:
        raise ctypes.WinError(error)  # type: ignore[attr-defined]
    try:
        if not to_text(descriptor, _SDDL_REVISION_1, _OWNER_AND_DACL, ctypes.byref(text), None):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        try:
            return ctypes.wstring_at(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.LocalFree(descriptor)

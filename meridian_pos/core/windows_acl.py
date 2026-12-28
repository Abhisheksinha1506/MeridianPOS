"""Private files and trusted system programs on Windows.

The Unix mode bits say nothing there about who can read a file.
"""

from __future__ import annotations

import ctypes
import os
import re
from pathlib import Path

# Security identifiers, because account names differ between Windows languages.
_SYSTEM, _ADMINISTRATORS, _OWNER_RIGHTS = "S-1-5-18", "S-1-5-32-544", "S-1-3-4"
# The same accounts, also as the short names that Windows uses in SDDL.
_TRUSTED = frozenset({_SYSTEM, "SY", _ADMINISTRATORS, "BA", _OWNER_RIGHTS, "OW"})

# Local user that install_windows.ps1 creates for the web server and the backup.
SERVICE_ACCOUNT = "meridian"

_SID = r"(?:S-[0-9-]+|[A-Z]{2})"
_SDDL = re.compile(rf"O:(?P<owner>{_SID})(?:G:{_SID})?D:(?:P|AR|AI)*(?P<entries>(?:\([^()]*\))*)")

_SE_FILE_OBJECT = 1
_OWNER_AND_DACL = 0x1 | 0x4
_SDDL_REVISION_1 = 1

# No inherited access. Full access for the same three accounts.
_PRIVATE_SDDL = "D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)"
_GENERIC_WRITE = 0x40000000
_CREATE_NEW = 1
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000  # Do not follow a link at the path.
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_MAX_PATH = 260
_MAX_SID_SIZE = 68
_SID_TYPE_USER = 1
_ERROR_NONE_MAPPED = 1332


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("descriptor", ctypes.c_void_p), ("inherit", ctypes.c_int)]


def system_tool(name: str) -> Path:
    """Return the full path of a program in the Windows system folder. Works on Windows only.

    Running a program by name also searches the current folder, where anyone may have put a program.
    Raises FileNotFoundError if Windows does not have it.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    buffer = ctypes.create_unicode_buffer(_MAX_PATH)
    if not 0 < kernel32.GetSystemDirectoryW(buffer, _MAX_PATH) < _MAX_PATH:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    tool = Path(buffer.value) / f"{name}.exe"
    if not tool.is_file():
        raise FileNotFoundError(f"{tool} is not installed.")
    return tool


def service_account_sid() -> str | None:
    """Return the identifier of this computer's MeridianPOS service account, or None without one. Windows only."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    computer, size = ctypes.create_unicode_buffer(_MAX_PATH), ctypes.c_uint32(_MAX_PATH)
    if not kernel32.GetComputerNameW(computer, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    # With the computer's name, an account of the same name in a domain is never found instead.
    name = f"{computer.value}\\{SERVICE_ACCOUNT}"
    sid, sid_size = ctypes.create_string_buffer(_MAX_SID_SIZE), ctypes.c_uint32(_MAX_SID_SIZE)
    domain, domain_size, kind = ctypes.create_unicode_buffer(_MAX_PATH), ctypes.c_uint32(_MAX_PATH), ctypes.c_uint32()
    if not advapi32.LookupAccountNameW(
        None, name, sid, ctypes.byref(sid_size), domain, ctypes.byref(domain_size), ctypes.byref(kind)
    ):
        error = ctypes.get_last_error()  # type: ignore[attr-defined]
        if error == _ERROR_NONE_MAPPED:
            return None
        raise ctypes.WinError(error)  # type: ignore[attr-defined]
    if kind.value != _SID_TYPE_USER:
        return None
    text = ctypes.c_void_p()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        return ctypes.wstring_at(text.value)
    finally:
        kernel32.LocalFree(text)


def private_sddl() -> str:
    """Return the access list of a new key file. The service account, if there is one, may only read it."""
    sid = service_account_sid()
    return f"{_PRIVATE_SDDL}(A;;FR;;;{sid})" if sid else _PRIVATE_SDDL


def create_private(path: Path) -> int:
    """Create a file that only SYSTEM, Administrators, and its owner can use, and return it open for writing.

    The service account may also read it, so that the server can use a key that an administrator created.

    The file has this access list from the start, so nobody can open it early and read it later.
    Works on Windows only. Raises FileExistsError if the path exists, or another OSError.
    """
    import msvcrt

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    to_descriptor = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    to_descriptor.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    to_descriptor.restype = ctypes.c_int
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(_SecurityAttributes),
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]  # fmt: skip
    create_file.restype = ctypes.c_void_p
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    descriptor = ctypes.c_void_p()
    if not to_descriptor(private_sddl(), _SDDL_REVISION_1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, 0)
        handle = create_file(
            str(path), _GENERIC_WRITE, 0, ctypes.byref(attributes), _CREATE_NEW, _FILE_FLAG_OPEN_REPARSE_POINT, None
        )
        error = ctypes.get_last_error()  # type: ignore[attr-defined]
    finally:
        kernel32.LocalFree(descriptor)
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(error)  # type: ignore[attr-defined]
    return msvcrt.open_osfhandle(handle, os.O_WRONLY)  # type: ignore[attr-defined]


def is_administrators_only(sddl: str) -> bool:
    """Return whether SYSTEM or Administrators own the item and nobody else has any access."""
    match = _SDDL.fullmatch(sddl)
    return match is not None and match["owner"] in _TRUSTED and not exposes_to_others(sddl)


def exposes_to_others(sddl: str, service_sid: str | None = None) -> bool:
    """Return whether an account other than SYSTEM, Administrators, the owner, and service_sid has any access.

    Anything that is not understood, including a missing access list, counts as exposed.
    """
    match = _SDDL.fullmatch(sddl)
    if match is None:
        return True
    trusted = _TRUSTED | {match["owner"], service_sid}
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

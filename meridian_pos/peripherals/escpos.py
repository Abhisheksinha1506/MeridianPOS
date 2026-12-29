"""Raw ESC/POS thermal receipt printer (58mm/80mm) and RJ11 cash drawer driver.

Supports LAN (TCP 9100), USB character device (/dev/usb/lp0), and Bluetooth SPP (/dev/rfcomm0)
using only the Python standard library.
"""

from __future__ import annotations

import re
import socket
import textwrap
from pathlib import Path
from typing import Protocol

from .hal import CashDrawer, PeripheralError, PeripheralErrorCode, ReceiptPrinter, TcpTransportConfig

ESC_INIT = b"\x1b@"
GS_CUT_PARTIAL = b"\x1dV\x42\x00"
# ESC p m t1 t2: pulse pin 2 (RJ11 drawer kick) for t1*2ms on, t2*2ms off.
ESC_DRAWER_KICK = b"\x1bp\x00\x19\xfa"

PAPER_WIDTHS = {58: 32, 80: 42}
_RULE = re.compile(r"([=-])\1{9,}")
_AMOUNT_LINE = re.compile(r"(?P<label>.*\S)\s+(?P<amount>[A-Z]{3} -?\d+\.\d{2})")


class EscPosTransport(Protocol):
    """Byte-level transport to an ESC/POS device."""

    def send(self, data: bytes) -> None: ...


class TcpEscPosTransport:
    """Send raw ESC/POS bytes to a LAN thermal printer (typically port 9100)."""

    def __init__(self, config: TcpTransportConfig) -> None:
        self._config = config

    def send(self, data: bytes) -> None:
        try:
            with socket.create_connection((self._config.host, self._config.port), timeout=self._config.timeout_sec) as sock:
                sock.sendall(data)
        except OSError as exc:
            raise PeripheralError(
                PeripheralErrorCode.TRANSPORT_UNAVAILABLE,
                f"Printer {self._config.host}:{self._config.port} unreachable: {exc}",
            ) from exc


class DeviceFileEscPosTransport:
    """Send raw ESC/POS bytes to a local USB (/dev/usb/lp0) or Bluetooth RFCOMM (/dev/rfcomm0) device."""

    def __init__(self, device_path: str | Path) -> None:
        self._path = Path(device_path)

    def send(self, data: bytes) -> None:
        try:
            with self._path.open("wb") as handle:
                handle.write(data)
                handle.flush()
        except OSError as exc:
            raise PeripheralError(
                PeripheralErrorCode.TRANSPORT_UNAVAILABLE,
                f"Device {self._path} write failed: {exc}",
            ) from exc


def fit_line(line: str, width: int) -> list[str]:
    """Fit one receipt line to the paper without losing text. An amount at the end stays at the right edge."""
    text = line.strip()
    if _RULE.fullmatch(text):
        return [text[0] * width]
    if len(line.rstrip()) <= width:
        return [line.rstrip()]
    indent = " " * (len(line) - len(line.lstrip()))
    amount_line = _AMOUNT_LINE.fullmatch(text)
    if amount_line is None:
        if len(text) <= width:  # A centered line of wider paper.
            return [text.center(width).rstrip()]
        return textwrap.wrap(text, width, initial_indent=indent, subsequent_indent=indent)
    label, amount = " ".join(amount_line["label"].split()), amount_line["amount"]
    lines = textwrap.wrap(label, width, initial_indent=indent, subsequent_indent=indent)
    if len(lines[-1]) + 1 + len(amount) <= width:
        lines[-1] += amount.rjust(width - len(lines[-1]))
    else:
        lines.append(amount.rjust(width))
    return lines


def format_escpos_receipt(receipt_text: str, paper_mm: int = 80, cut: bool = True) -> bytes:
    """Encode receipt text into raw ESC/POS bytes, refitted to 58mm (32 chars) or 80mm (42 chars)."""
    if paper_mm not in PAPER_WIDTHS:
        raise ValueError("paper_mm must be 58 or 80.")
    width = PAPER_WIDTHS[paper_mm]
    lines = [part for line in receipt_text.splitlines() for part in fit_line(line, width)]
    payload = "\n".join(lines).encode("ascii", errors="replace")
    parts = [ESC_INIT, payload, b"\n\n\n\n"]
    if cut:
        parts.append(GS_CUT_PARTIAL)
    return b"".join(parts)


class EscPosReceiptPrinter(ReceiptPrinter):
    """Silent ESC/POS receipt printer over LAN, USB device file, or Bluetooth SPP."""

    def __init__(self, transport: EscPosTransport, paper_mm: int = 80, cut: bool = True) -> None:
        if paper_mm not in PAPER_WIDTHS:
            raise ValueError("paper_mm must be 58 or 80.")
        self._transport = transport
        self._paper_mm = paper_mm
        self._cut = cut

    def print_receipt(self, receipt_text: str) -> None:
        self._transport.send(format_escpos_receipt(receipt_text, paper_mm=self._paper_mm, cut=self._cut))


class EscPosCashDrawer(CashDrawer):
    """Triggers the RJ11/RJ12 cash drawer kick (ESC p) through an ESC/POS printer."""

    def __init__(self, transport: EscPosTransport, pulse: bytes = ESC_DRAWER_KICK) -> None:
        self._transport = transport
        self._pulse = pulse

    def open(self) -> None:
        self._transport.send(self._pulse)

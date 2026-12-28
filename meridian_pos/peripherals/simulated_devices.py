"""Simulated barcode scanner, cash drawer, and thermal receipt printer behind HAL interfaces."""

from __future__ import annotations

from collections import deque
from typing import Iterable

from .hal import BarcodeScanner, CashDrawer, ReceiptPrinter


class SimulatedCashDrawer(CashDrawer):
    """In-memory simulated cash drawer recording kick events."""

    def __init__(self) -> None:
        self.open_count = 0

    def open(self) -> None:
        self.open_count += 1


class SimulatedReceiptPrinter(ReceiptPrinter):
    """In-memory simulated 42-column thermal receipt printer."""

    def __init__(self) -> None:
        self.printed_receipts: list[str] = []

    def print_receipt(self, receipt_text: str) -> None:
        self.printed_receipts.append(receipt_text)


class SimulatedBarcodeScanner(BarcodeScanner):
    """In-memory simulated scanner that returns queued codes in order."""

    def __init__(self, codes: Iterable[str] = ()) -> None:
        self.codes = deque(codes)

    def read_code(self) -> str | None:
        return self.codes.popleft() if self.codes else None

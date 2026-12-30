"""Hardware Abstraction Layer interfaces and transport models for POS peripherals."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Callable


class PeripheralErrorCode(str, Enum):
    """Standardized device communication and fiscal error taxonomy."""

    OK = "0000"
    NAK = "0015"
    WRONG_STATE = "FFF6"
    FISCAL_BLOCKED = "0100"
    FISCAL_MODE = "0101"
    DECLINED = "0116"
    TIMEOUT = "0200"
    TRANSPORT_UNAVAILABLE = "0201"
    CONFIRM_BY_HAND = "0300"


class PeripheralError(Exception):
    """Exception raised by peripheral drivers with a standardized error code."""

    def __init__(self, code: PeripheralErrorCode, message: str) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code = code


@dataclass(frozen=True)
class SerialTransportConfig:
    """RS-232 / virtual COM port configuration."""

    port: str
    baudrate: int = 115200
    byte_size: int = 8
    parity: str = "NONE"
    stop_bits: int = 1
    receive_timeout_ms: int = 30000
    send_timeout_ms: int = 50000


@dataclass(frozen=True)
class TcpTransportConfig:
    """Ethernet TCP/IP peripheral connection configuration."""

    host: str
    port: int
    timeout_sec: int = 150


class CashDrawer(ABC):
    @abstractmethod
    def open(self) -> None:
        """Trigger cash drawer kick."""


class ReceiptPrinter(ABC):
    @abstractmethod
    def print_receipt(self, receipt_text: str) -> None:
        """Print a formatted receipt to the thermal printer."""


class BarcodeScanner(ABC):
    @abstractmethod
    def read_code(self) -> str | None:
        """Return the next scanned code, or None if nothing was scanned."""


class CustomerDisplay(ABC):
    @abstractmethod
    def show_message(self, line1: str, line2: str = "") -> None:
        """Render text on the pole/customer display."""


class FiscalDevice(ABC):
    @abstractmethod
    def start_of_day(self, business_date: str) -> None:
        """Initialize fiscal unit for a new business date."""

    @abstractmethod
    def end_of_day(self, business_date: str) -> str:
        """Close fiscal day and return serialized Z-report payload."""


class AsyncPaymentStatus(str, Enum):
    """Lifecycle states for asynchronous dynamic UPI QR / smart-POS payments."""

    PENDING = "pending"
    APPROVED = "approved"
    DECLINED = "declined"
    EXPIRED = "expired"


@dataclass(frozen=True)
class AsyncPaymentUpdate:
    """Status snapshot returned by polling or delivered to a webhook callback."""

    reference_id: str
    status: AsyncPaymentStatus
    approval_code: str = ""
    qr_uri: str = ""
    error: str = ""


class PaymentTerminal(ABC):
    # False if staff confirm each payment by hand, because no connected device or provider can.
    confirms_payments = True

    @abstractmethod
    def authorize(self, amount_cents: int, reference_id: str, method: str = "card") -> str:
        """Authorize a payment by card, UPI, or meal voucher and return an approval code.

        Raises PeripheralError if the payment is declined or its result is unknown.
        """

    @abstractmethod
    def void(self, reference_id: str) -> None:
        """Void a prior authorization. Raises WRONG_STATE if the terminal does not know the reference."""

    @abstractmethod
    def refund(self, amount_cents: int, reference_id: str, refund_id: str) -> str:
        """Refund part or all of a payment and return an approval code.

        A repeated refund_id must return the first result without a second refund.
        """

    def initiate_qr_payment(
        self,
        amount_cents: int,
        reference_id: str,
        vpa: str = "merchant@upi",
        merchant_name: str = "MeridianPOS",
        on_update: Callable[[AsyncPaymentUpdate], None] | None = None,
    ) -> AsyncPaymentUpdate:
        """Start an asynchronous dynamic QR payment in PENDING state."""
        raise NotImplementedError("This terminal does not support dynamic QR payments.")

    def poll_qr_payment(self, reference_id: str) -> AsyncPaymentUpdate:
        """Poll the current status of a dynamic QR payment."""
        raise NotImplementedError("This terminal does not support dynamic QR polling.")

    def handle_payment_webhook(
        self, reference_id: str, status: AsyncPaymentStatus, approval_code: str = "", error: str = ""
    ) -> AsyncPaymentUpdate:
        """Apply an inbound webhook notification and transition a pending payment."""
        raise NotImplementedError("This terminal does not support payment webhooks.")

"""EFT-POS / Payment terminal driver and local simulator."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlencode

from .hal import AsyncPaymentStatus, AsyncPaymentUpdate, PaymentTerminal, PeripheralError, PeripheralErrorCode


def build_upi_qr_uri(vpa: str, merchant_name: str, amount_paise: int, txn_ref: str, note: str = "") -> str:
    """Return a standard NPCI UPI deep-link URI suitable for rendering as a dynamic payment QR."""
    if not vpa.strip() or "@" not in vpa:
        raise ValueError("A valid UPI VPA (e.g. merchant@upi) is required.")
    if amount_paise < 1:
        raise ValueError("UPI amount must be at least 1 paisa.")
    if not txn_ref.strip():
        raise ValueError("Transaction reference is required.")
    amount_str = str((Decimal(amount_paise) / Decimal(100)).quantize(Decimal("0.01")))
    params = {"pa": vpa.strip(), "pn": merchant_name.strip() or "MeridianPOS", "tr": txn_ref.strip(), "am": amount_str, "cu": "INR"}
    if note.strip():
        params["tn"] = note.strip()
    return f"upi://pay?{urlencode(params, safe='@', quote_via=quote)}"  # Payment apps show a "+" as a plus sign.


class PaymentTransactionType(str, Enum):
    SALE = "sale"
    VOID = "void"
    REFUND = "refund"
    MEAL_VOUCHER = "meal_voucher"
    UPI = "upi"


@dataclass(frozen=True)
class PaymentRequest:
    """Normalized payment request sent to an EFT-POS terminal."""

    reference_id: str
    tx_type: PaymentTransactionType
    amount_cents: int
    acquirer_id: int = 62
    allow_without_pin: bool = True


@dataclass(frozen=True)
class PaymentResponse:
    """Normalized EFT-POS response and receipt slip text."""

    approved: bool
    approval_code: str
    reference_id: str
    amount_cents: int
    slip_text: str


class ManualPaymentTerminal(PaymentTerminal):
    """Card, UPI, and voucher payments that staff take outside MeridianPOS and confirm with a reference.

    Nothing here can charge, void, or refund, so every call fails. TenderProcessor and ReturnService
    record the confirmed references instead.
    """

    confirms_payments = False

    @staticmethod
    def _refuse() -> PeripheralError:
        return PeripheralError(PeripheralErrorCode.CONFIRM_BY_HAND, "Check this payment by hand and enter its reference.")

    def authorize(self, amount_cents: int, reference_id: str, method: str = "card") -> str:
        raise self._refuse()

    def void(self, reference_id: str) -> None:
        raise self._refuse()

    def refund(self, amount_cents: int, reference_id: str, refund_id: str) -> str:
        raise self._refuse()


class SimulatedPaymentTerminal(PaymentTerminal):
    """Deterministic clean-room EFT-POS terminal simulator for testing and offline dev.

    With state_path, approved payments survive a restart, as they do on a real terminal.
    Payment methods in declined_methods are refused.
    """

    def __init__(self, acquirer_id: int = 62, slip_width: int = 42, state_path: Path | None = None) -> None:
        self.acquirer_id = acquirer_id
        self.slip_width = slip_width
        self.declined_methods: set[str] = set()
        self._state_path = state_path
        self._transactions: dict[str, int] = {}
        self._refunds: dict[str, list] = {}
        self._qr_sessions: dict[str, tuple[int, AsyncPaymentUpdate, Callable[[AsyncPaymentUpdate], None] | None]] = {}
        self._load()

    def _load(self) -> None:
        if self._state_path is not None and self._state_path.exists():
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
            self._transactions, self._refunds = state["payments"], state["refunds"]

    def _save(self) -> None:
        if self._state_path is not None:
            temporary = self._state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"payments": self._transactions, "refunds": self._refunds}), encoding="utf-8")
            os.replace(temporary, self._state_path)

    def open_references(self) -> set[str]:
        """Return the references of approved payments that were not voided."""
        self._load()
        return set(self._transactions)

    def authorize(self, amount_cents: int, reference_id: str, method: str = "card") -> str:
        if amount_cents <= 0:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, "Authorization amount must be positive.")
        if method in self.declined_methods:
            raise PeripheralError(PeripheralErrorCode.DECLINED, f"Payment by {method} was declined.")
        self._load()
        code = hashlib.sha256(f"{reference_id}:{amount_cents}".encode("utf-8")).hexdigest()[:8].upper()
        self._transactions[reference_id] = amount_cents
        self._save()
        return code

    def void(self, reference_id: str) -> None:
        self._load()
        if reference_id not in self._transactions:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, f"Unknown transaction reference: {reference_id}")
        del self._transactions[reference_id]
        self._save()

    def refunded_total(self) -> int:
        """Return the sum of all refunds."""
        self._load()
        return sum(amount for _, amount, _ in self._refunds.values())

    def initiate_qr_payment(
        self,
        amount_cents: int,
        reference_id: str,
        vpa: str = "merchant@upi",
        merchant_name: str = "MeridianPOS",
        on_update: Callable[[AsyncPaymentUpdate], None] | None = None,
    ) -> AsyncPaymentUpdate:
        if amount_cents <= 0:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, "QR payment amount must be positive.")
        if "upi" in self.declined_methods:
            raise PeripheralError(PeripheralErrorCode.DECLINED, "UPI payments are declined.")
        qr_uri = build_upi_qr_uri(vpa, merchant_name, amount_cents, reference_id)
        update = AsyncPaymentUpdate(reference_id=reference_id, status=AsyncPaymentStatus.PENDING, qr_uri=qr_uri)
        self._qr_sessions[reference_id] = (amount_cents, update, on_update)
        return update

    def poll_qr_payment(self, reference_id: str) -> AsyncPaymentUpdate:
        if reference_id not in self._qr_sessions:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, f"Unknown QR payment reference: {reference_id}")
        return self._qr_sessions[reference_id][1]

    def handle_payment_webhook(
        self, reference_id: str, status: AsyncPaymentStatus, approval_code: str = "", error: str = ""
    ) -> AsyncPaymentUpdate:
        if reference_id not in self._qr_sessions:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, f"Unknown QR payment reference: {reference_id}")
        amount_cents, current, callback = self._qr_sessions[reference_id]
        if current.status != AsyncPaymentStatus.PENDING:
            return current
        code = approval_code
        if status == AsyncPaymentStatus.APPROVED:
            if not code:
                code = hashlib.sha256(f"{reference_id}:{amount_cents}".encode("utf-8")).hexdigest()[:8].upper()
            self._load()
            self._transactions[reference_id] = amount_cents
            self._save()
        updated = AsyncPaymentUpdate(
            reference_id=reference_id, status=status, approval_code=code, qr_uri=current.qr_uri, error=error
        )
        self._qr_sessions[reference_id] = (amount_cents, updated, callback)
        if callback is not None:
            callback(updated)
        return updated

    def refund(self, amount_cents: int, reference_id: str, refund_id: str) -> str:
        if amount_cents <= 0:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, "Refund amount must be positive.")
        self._load()
        if refund_id in self._refunds:
            return self._refunds[refund_id][2]
        refunded = sum(amount for ref, amount, _ in self._refunds.values() if ref == reference_id)
        if amount_cents > self._transactions.get(reference_id, 0) - refunded:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, "Refund exceeds the original payment.")
        code = hashlib.sha256(f"REF:{refund_id}:{amount_cents}".encode("utf-8")).hexdigest()[:8].upper()
        self._refunds[refund_id] = [reference_id, amount_cents, code]
        self._save()
        return code

    def process(self, req: PaymentRequest) -> PaymentResponse:
        """Execute a PaymentRequest and render a formatted 42-column slip."""
        methods = {
            PaymentTransactionType.SALE: "card",
            PaymentTransactionType.MEAL_VOUCHER: "meal_voucher",
            PaymentTransactionType.UPI: "upi",
        }
        if req.tx_type in methods:
            code = self.authorize(req.amount_cents, req.reference_id, methods[req.tx_type])
        elif req.tx_type == PaymentTransactionType.VOID:
            self.void(req.reference_id)
            code = "VOIDOK"
        elif req.tx_type == PaymentTransactionType.REFUND:
            code = self.refund(req.amount_cents, req.reference_id, f"REF:{req.reference_id}")
        else:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, f"Unsupported tx_type: {req.tx_type}")

        slip = "\n".join(
            [
                "=" * self.slip_width,
                f"MERIDIAN EFT-POS ({req.tx_type.value.upper()})".center(self.slip_width),
                f"REF: {req.reference_id}",
                f"ACQUIRER: {req.acquirer_id}",
                f"AMOUNT: {req.amount_cents / 100:.2f}",
                f"APPROVAL: {code}",
                "=" * self.slip_width,
            ]
        )
        return PaymentResponse(
            approved=True,
            approval_code=code,
            reference_id=req.reference_id,
            amount_cents=req.amount_cents,
            slip_text=slip,
        )

"""Tender validation and electronic payment authorization with crash-safe reversal."""

from __future__ import annotations

import re
import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..peripherals.hal import PaymentTerminal, PeripheralError, PeripheralErrorCode

CASH = "cash"
ELECTRONIC_TENDERS = ("card", "upi", "meal_voucher")
TENDER_NAMES = {CASH: "Cash", "card": "Card", "upi": "UPI", "meal_voucher": "Meal voucher"}


_REFERENCE = re.compile(r"(?=.*[A-Z0-9])[A-Z0-9-]{4,35}")
_CARD_NUMBER_DIGITS = range(13, 20)
_LABEL_WIDTH = 24
UPI_ID_MISSING = "UPI is off: set the store's UPI ID in Manager, Store & Country Setup, or with store-setup."


class PaymentHeld(RuntimeError):
    """The customer has paid outside MeridianPOS, but the sale is not saved. The same payment can be used again."""


def clean_reference(text: str, tender_type: str = "") -> str:
    """Return a payment or refund reference in upper case.

    A UPI reference also loses its hyphens, so that each payment has only one spelling.

    Raises ValueError if it is not a reference, or if it could be a card number, which must never be stored.
    """
    reference = text.strip().upper()
    if tender_type == "upi":
        reference = reference.replace("-", "")
    if not _REFERENCE.fullmatch(reference):
        raise ValueError("Enter the payment reference: 4 to 35 letters, digits, or hyphens.")
    digits = reference.replace("-", "")
    if digits.isdigit() and len(digits) in _CARD_NUMBER_DIGITS:
        raise ValueError("This looks like a card number. Enter the approval code or reference from the slip.")
    return reference


@dataclass(frozen=True)
class Tender:
    """Payment offered by the customer. For cash, the amount handed over before change.

    reference identifies a payment that staff confirmed by hand. With a payment terminal it stays empty.
    """

    tender_type: str
    amount_paise: int
    reference: str = ""


def tender_lines(tender_type: str, code: str, amount_paise: int, amount: Callable[[str, int], str]) -> list[str]:
    """Return the receipt lines of an electronic payment. A long reference gets its own line."""
    name = TENDER_NAMES[tender_type]
    label = f"{name} {code}".strip() + ":"
    if len(label) <= _LABEL_WIDTH:
        return [amount(label, amount_paise)]
    return [amount(f"{name}:", amount_paise), f"  Ref: {code}"]


def apply_tenders(tenders: list[Tender], total_paise: int) -> tuple[list[Tender], int]:
    """Validate tenders against a total.

    Returns the tenders with cash reduced by the change, without empty ones, and the change.
    Raises ValueError if they do not cover the total or an electronic payment exceeds it.
    """
    if any(t.tender_type not in TENDER_NAMES for t in tenders):
        raise ValueError(f"Tender type must be one of: {', '.join(TENDER_NAMES)}.")
    if any(t.amount_paise < 0 or (t.amount_paise == 0 and t.tender_type != CASH) for t in tenders):
        raise ValueError("Tender amounts must be positive.")
    if sum(t.tender_type == CASH for t in tenders) > 1:
        raise ValueError("Enter cash only once.")
    if sum(t.amount_paise for t in tenders if t.tender_type != CASH) > total_paise:
        raise ValueError("Card, UPI, and voucher payments cannot exceed the total.")
    offered = sum(t.amount_paise for t in tenders)
    if offered < total_paise:
        raise ValueError("The payments do not cover the total.")
    change = offered - total_paise
    applied = [replace(t, amount_paise=t.amount_paise - change) if t.tender_type == CASH else t for t in tenders]
    return [t for t in applied if t.amount_paise > 0], change


class TenderProcessor:
    """Tracks each electronic payment in sale_tenders so that no charge is left without a sale.

    Status: 'authorizing' before the terminal is called, then 'approved', then 'settled' in the
    sale's commit transaction. A payment without a sale is voided; 'void_failed' is retried later.

    A payment that staff confirmed by hand (manual = 1) starts as 'approved', because the money has
    already moved. It can never be voided from here: without a sale it stays 'void_failed' until the
    same sale uses it again, or an admin resolves it after refunding the customer.
    """

    def __init__(self, db: DatabaseManager, terminal: PaymentTerminal, audit: AuditLogger) -> None:
        self._db = db
        self._terminal = terminal
        self._audit = audit

    def with_references(self, tenders: list[Tender], upi_id: str) -> list[Tender]:
        """Check the references of electronic tenders if staff confirm payments; otherwise drop them.

        Raises ValueError if a reference is missing or wrong, or for UPI without the store's UPI ID.
        """
        if self._terminal.confirms_payments:
            return [replace(t, reference="") for t in tenders]
        if not upi_id and any(t.tender_type == "upi" for t in tenders):
            raise ValueError(UPI_ID_MISSING)
        return [t if t.tender_type == CASH else replace(t, reference=clean_reference(t.reference, t.tender_type)) for t in tenders]

    def release_for_retry(self, sale_id: str, tenders: list[Tender]) -> None:
        """Prepare another try of an uncommitted sale, so that no customer pays twice.

        Terminal payments are voided. Payments confirmed by hand are kept, and tenders must repeat them.
        Raises RuntimeError if that is not the case.
        """
        self.release(sale_id, manual=False)
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT tender_type, amount_paise, approval_code, status FROM sale_tenders "
                "WHERE sale_id = ? AND manual = 1",
                (sale_id,),
            ).fetchall()
        if any(row["status"] == "voided" for row in rows):
            raise RuntimeError("A payment of this sale was marked as refunded. Clear the order and start a new sale.")
        for row in rows:
            if Tender(row["tender_type"], row["amount_paise"], row["approval_code"]) not in tenders:
                raise RuntimeError(
                    f"This sale already has a confirmed {TENDER_NAMES[row['tender_type']]} payment "
                    f"{row['approval_code']}. Use exactly that payment, or refund it "
                    "and resolve it with payment-review."
                )

    @staticmethod
    def reserve(conn: sqlite3.Connection, sale_id: str, tenders: list[Tender]) -> None:
        """Record the tenders of a pending sale, replacing those of an earlier, already released attempt.

        Raises ValueError if a UPI reference was already used, because one payment pays one bill.
        """
        upi = [t.reference for t in tenders if t.tender_type == "upi" and t.reference]
        for reference in upi:
            if upi.count(reference) > 1 or conn.execute(
                "SELECT 1 FROM sale_tenders WHERE sale_id <> ? AND tender_type = 'upi' AND manual = 1 "
                "AND approval_code = ?",
                (sale_id, reference),
            ).fetchone():
                raise ValueError(f"UPI reference {reference} was already used. Check the customer's payment.")
        conn.execute("DELETE FROM sale_tenders WHERE sale_id = ?", (sale_id,))
        now = datetime.now(timezone.utc).isoformat()
        conn.executemany(
            "INSERT INTO sale_tenders (tender_id, sale_id, tender_type, amount_paise, status, approval_code, manual, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    str(uuid.uuid4()),
                    sale_id,
                    t.tender_type,
                    t.amount_paise,
                    "approved" if t.tender_type == CASH or t.reference else "authorizing",
                    t.reference,
                    int(bool(t.reference)),
                    now,
                )
                for t in tenders
            ],
        )

    def authorize(self, sale_id: str) -> None:
        """Charge every electronic tender of the sale. The caller must release the sale on failure."""
        for row in self._outstanding(sale_id):
            if row["manual"]:
                continue
            code = self._terminal.authorize(row["amount_paise"], row["tender_id"], row["tender_type"])
            with self._db.transaction(immediate=True) as conn:
                approved = conn.execute(
                    "UPDATE sale_tenders SET status = 'approved', approval_code = ? "
                    "WHERE tender_id = ? AND status = 'authorizing'",
                    (code, row["tender_id"]),
                ).rowcount
            if approved != 1:  # Another process released this sale while the customer paid.
                self._terminal.void(row["tender_id"])
                raise RuntimeError("The sale was cancelled during payment. The payment was voided.")

    @staticmethod
    def settle(conn: sqlite3.Connection, sale_id: str) -> None:
        """Mark all tenders settled inside the sale's commit transaction.

        Raises RuntimeError if a payment is not approved, for example because it was voided meanwhile.
        """
        if conn.execute(
            "SELECT 1 FROM sale_tenders WHERE sale_id = ? AND status <> 'approved'", (sale_id,)
        ).fetchone():
            raise RuntimeError("A payment of this sale is no longer approved; nothing was committed.")
        conn.execute("UPDATE sale_tenders SET status = 'settled' WHERE sale_id = ?", (sale_id,))

    def release(self, sale_id: str, manual: bool = True) -> None:
        """Void every electronic payment of an uncommitted sale.

        Raises RuntimeError if a payment could not be voided, or PaymentHeld if staff confirmed one by hand,
        unless manual is False. Such a payment stays recorded for another try.
        """
        failed, held = [], []
        for row in self._outstanding(sale_id):
            if row["manual"]:
                if manual:
                    held.append(row)
                continue
            # Claim the payment before calling the terminal, so that a commit in progress cannot settle it.
            with self._db.transaction(immediate=True) as conn:
                claimed = conn.execute(
                    "UPDATE sale_tenders SET status = 'void_failed' WHERE tender_id = ? AND status <> 'settled'",
                    (row["tender_id"],),
                ).rowcount
            if claimed != 1:
                continue
            status = "voided"
            try:
                self._terminal.void(row["tender_id"])
            except PeripheralError as exc:
                # An unconfirmed charge that the terminal does not know was never made.
                if not (not row["approval_code"] and exc.code == PeripheralErrorCode.WRONG_STATE):
                    status = "void_failed"
                    failed.append(f"{row['tender_type']} {row['amount_paise']} paise ({exc})")
            with self._db.transaction(immediate=True) as conn:
                conn.execute("UPDATE sale_tenders SET status = ? WHERE tender_id = ?", (status, row["tender_id"]))
        if failed:
            detail = f"Payment not reversed: {'; '.join(failed)}. Check the payment terminal."
            self._audit.record("payments", "void_failed", f"sale={sale_id} {detail}", level="ERROR")
            raise RuntimeError(detail)
        if held:
            self._hold(sale_id, held)

    def _hold(self, sale_id: str, rows: list[sqlite3.Row]) -> None:
        """Keep payments that staff confirmed by hand, and raise PaymentHeld. The first time is logged."""
        with self._db.transaction(immediate=True) as conn:
            newly_held = conn.execute(
                "UPDATE sale_tenders SET status = 'void_failed' WHERE sale_id = ? AND manual = 1 AND status = 'approved'",
                (sale_id,),
            ).rowcount
        payments = ", ".join(f"{TENDER_NAMES[row['tender_type']]} {row['approval_code']}" for row in rows)
        if newly_held:
            self._audit.record("payments", "payment_held", f"sale={sale_id} {payments} paid without a sale", level="ERROR")
        raise PaymentHeld(
            f"The sale is not saved, but the customer has paid ({payments}). Press Pay again to finish it, "
            "or refund the customer and use payment-review."
        )

    def unresolved(self) -> list[sqlite3.Row]:
        """Return payments that could not be voided and refunds that are not confirmed."""
        with self._db.transaction() as conn:
            return conn.execute(
                "SELECT tender_id AS id, tender_type, amount_paise, approval_code, created_at FROM sale_tenders "
                "WHERE status = 'void_failed' UNION ALL "
                "SELECT refund_id, tender_type, amount_paise, approval_code, created_at FROM return_tenders "
                "WHERE status = 'refunding' ORDER BY created_at"
            ).fetchall()

    def resolve(self, payment_id: str, actor: str) -> None:
        """Mark a payment as voided or refunded after someone checked it on the payment terminal."""
        with self._db.transaction(immediate=True) as conn:
            updated = conn.execute(
                "UPDATE sale_tenders SET status = 'voided' WHERE tender_id = ? AND status = 'void_failed'", (payment_id,)
            ).rowcount
            updated += conn.execute(
                "UPDATE return_tenders SET status = 'refunded', approval_code = 'MANUAL' "
                "WHERE refund_id = ? AND status = 'refunding'",
                (payment_id,),
            ).rowcount
            if updated != 1:
                raise ValueError(f"No unresolved payment {payment_id}.")
        self._audit.record(actor, "payment_resolved", f"payment={payment_id}", level="WARNING")

    def _outstanding(self, sale_id: str) -> list[sqlite3.Row]:
        with self._db.transaction() as conn:
            return conn.execute(
                "SELECT tender_id, tender_type, amount_paise, approval_code, manual FROM sale_tenders "
                "WHERE sale_id = ? AND tender_type <> ? AND status IN ('authorizing', 'approved', 'void_failed') "
                "ORDER BY rowid",
                (sale_id, CASH),
            ).fetchall()

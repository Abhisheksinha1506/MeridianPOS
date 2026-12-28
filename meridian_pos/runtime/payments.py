"""Tender validation and electronic payment authorization with crash-safe reversal."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..peripherals.hal import PaymentTerminal, PeripheralError, PeripheralErrorCode

CASH = "cash"
ELECTRONIC_TENDERS = ("card", "upi", "meal_voucher")
TENDER_NAMES = {CASH: "Cash", "card": "Card", "upi": "UPI", "meal_voucher": "Meal voucher"}


@dataclass(frozen=True)
class Tender:
    """Payment offered by the customer. For cash, the amount handed over before change."""

    tender_type: str
    amount_paise: int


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
        raise ValueError(f"Insufficient payment tendered: {offered} < {total_paise}")
    change = offered - total_paise
    applied = [replace(t, amount_paise=t.amount_paise - change) if t.tender_type == CASH else t for t in tenders]
    return [t for t in applied if t.amount_paise > 0], change


class TenderProcessor:
    """Tracks each electronic payment in sale_tenders so that no charge is left without a sale.

    Status: 'authorizing' before the terminal is called, then 'approved', then 'settled' in the
    sale's commit transaction. A payment without a sale is voided; 'void_failed' is retried later.
    """

    def __init__(self, db: DatabaseManager, terminal: PaymentTerminal, audit: AuditLogger) -> None:
        self._db = db
        self._terminal = terminal
        self._audit = audit

    @staticmethod
    def reserve(conn: sqlite3.Connection, sale_id: str, tenders: list[Tender]) -> None:
        """Record the tenders of a pending sale, replacing those of an earlier, already released attempt."""
        conn.execute("DELETE FROM sale_tenders WHERE sale_id = ?", (sale_id,))
        now = datetime.now(timezone.utc).isoformat()
        conn.executemany(
            "INSERT INTO sale_tenders (tender_id, sale_id, tender_type, amount_paise, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    str(uuid.uuid4()),
                    sale_id,
                    t.tender_type,
                    t.amount_paise,
                    "approved" if t.tender_type == CASH else "authorizing",
                    now,
                )
                for t in tenders
            ],
        )

    def authorize(self, sale_id: str) -> None:
        """Charge every electronic tender of the sale. The caller must release the sale on failure."""
        for row in self._outstanding(sale_id):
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

    def release(self, sale_id: str) -> None:
        """Void every electronic payment of an uncommitted sale.

        Raises RuntimeError if a payment could not be voided. It stays recorded for another try.
        """
        failed = []
        for row in self._outstanding(sale_id):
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
                "SELECT tender_id, tender_type, amount_paise, approval_code FROM sale_tenders "
                "WHERE sale_id = ? AND tender_type <> ? AND status IN ('authorizing', 'approved', 'void_failed') "
                "ORDER BY rowid",
                (sale_id, CASH),
            ).fetchall()

"""QSR register: shifts, crash-safe sales with split tenders, FY invoice numbers, and receipts."""

from __future__ import annotations

import json
import sqlite3
import textwrap
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Callable

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.localization import (
    COUNTRY_PROFILES,
    CountryProfile,
    LocalizationService,
    StoreLocalization,
    build_receipt_header,
    financial_year_for_date as _localized_fy,
    format_money,
)
from ..core.logging_audit import AuditLogger
from ..core.security import OPERATORS, DBAuthManager, SessionToken
from ..peripherals.hal import CashDrawer, PaymentTerminal, ReceiptPrinter
from ..peripherals.payment_driver import SimulatedPaymentTerminal
from ..peripherals.simulated_devices import SimulatedCashDrawer, SimulatedReceiptPrinter
from ..transfer.client import enqueue_batch
from .cart import Cart
from .cash import expected_cash
from .inventory import move_stock
from .kitchen import create_kitchen_order
from .payments import CASH, PaymentHeld, Tender, TenderProcessor, apply_tenders, tender_lines

RECEIPT_WIDTH = 42
DEFAULT_RECEIPT_NAME = "MERIDIAN QSR"


def financial_year_for_date(business_date: str, fy_start_month: int = 4) -> str:
    """Compute financial year label, defaulting to Indian Apr 1 - Mar 31 (e.g. 2026-12-27 -> FY26-27)."""
    return _localized_fy(business_date, fy_start_month=fy_start_month)


def next_sequence(conn: sqlite3.Connection, table: str, key: str) -> int:
    """Take the next document number of a sequence key inside the caller's transaction."""
    row = conn.execute(f"SELECT last_seq FROM {table} WHERE financial_year = ?", (key,)).fetchone()
    number = int(row["last_seq"]) + 1 if row else 1
    conn.execute(f"INSERT OR REPLACE INTO {table} (financial_year, last_seq) VALUES (?, ?)", (key, number))
    return number


def allocate_document_no(conn: sqlite3.Connection, table: str, prefix: str, fy: str, config: StoreConfig) -> str:
    """Allocate a unique invoice or credit-note number, partitioned by terminal_id for secondary tills."""
    if config.device_number in ("1", "01"):
        seq = next_sequence(conn, table, fy)
        return f"{prefix}/{seq:06d}"
    seq = next_sequence(conn, table, f"{config.terminal_id}:{fy}")
    return f"{prefix}/{config.terminal_id}/{seq:06d}"


def receipt_title(header: str, title: str) -> list[str]:
    """Return the centered top lines of a receipt: the store's header, or the default name, and the title."""
    if not header:
        return [f"{DEFAULT_RECEIPT_NAME} - {title}".center(RECEIPT_WIDTH)]
    lines = [part for line in header.splitlines() for part in textwrap.wrap(line, RECEIPT_WIDTH)]
    return [line.center(RECEIPT_WIDTH) for line in [*lines, title]]


def format_inr(paise: int) -> str:
    """Format integer paise as INR decimal string without using floats."""
    d = (Decimal(paise) / Decimal(100)).quantize(Decimal("0.01"))
    return f"INR {d}"


@dataclass(frozen=True)
class Shift:
    shift_id: str
    terminal_id: str
    operator: str
    business_date: str
    status: str
    opening_float_paise: int
    closing_cash_paise: int | None


@dataclass(frozen=True)
class ShiftCloseReport:
    shift: Shift
    committed_sale_count: int
    shift_subtotal_paise: int
    shift_cgst_paise: int
    shift_sgst_paise: int
    shift_total_paise: int
    expected_cash_paise: int
    day_sale_count: int
    day_total_paise: int
    counted_cash_paise: int | None = None
    variance_paise: int | None = None
    shift_return_count: int = 0
    shift_return_paise: int = 0
    shift_igst_paise: int = 0
    shift_round_off_paise: int = 0


@dataclass(frozen=True)
class SaleReceipt:
    sale_id: str
    idempotency_key: str
    invoice_no: str
    financial_year: str
    subtotal_paise: int
    cgst_paise: int
    sgst_paise: int
    total_paise: int
    tendered_paise: int
    change_paise: int
    receipt_text: str
    device_warning: str = ""
    low_stock: tuple[str, ...] = ()
    igst_paise: int = 0
    round_off_paise: int = 0


class ShiftManager:
    """Manages operator shift open/close and day totals."""

    def __init__(
        self,
        db: DatabaseManager,
        auth: DBAuthManager,
        audit: AuditLogger,
        config: StoreConfig,
        localization: LocalizationService | None = None,
    ) -> None:
        self._db = db
        self._auth = auth
        self._audit = audit
        self._config = config
        self._localization = localization

    def get_open_shift(self) -> Shift | None:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT shift_id, terminal_id, operator, business_date, status, opening_float_paise, closing_cash_paise "
                "FROM shifts WHERE terminal_id = ? AND status = 'open'",
                (self._config.terminal_id,),
            ).fetchone()
        if not row:
            return None
        return Shift(
            shift_id=row["shift_id"],
            terminal_id=row["terminal_id"],
            operator=row["operator"],
            business_date=row["business_date"],
            status=row["status"],
            opening_float_paise=int(row["opening_float_paise"]),
            closing_cash_paise=row["closing_cash_paise"],
        )

    def open_shift(self, token: SessionToken, business_date: str, opening_float_paise: int) -> Shift:
        self._auth.verify_token(token, required_roles=OPERATORS)
        if opening_float_paise < 0:
            raise ValueError("Opening float cannot be negative.")
        business_date = date.fromisoformat(business_date).isoformat()

        shift_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with self._db.transaction(immediate=True) as conn:
            if conn.execute(
                "SELECT 1 FROM shifts WHERE terminal_id = ? AND status = 'open'",
                (self._config.terminal_id,),
            ).fetchone():
                raise ValueError(f"A shift is already open on terminal {self._config.terminal_id}.")
            if conn.execute(
                "SELECT 1 FROM fiscal_z_reports WHERE terminal_id = ? AND business_date = ?",
                (self._config.terminal_id, business_date),
            ).fetchone():
                raise ValueError(f"Business date {business_date} is closed: its Z-report has been issued.")
            conn.execute(
                """
                INSERT INTO shifts
                (shift_id, terminal_id, operator, business_date, status, opening_float_paise, opened_at)
                VALUES (?, ?, ?, ?, 'open', ?, ?)
                """,
                (shift_id, self._config.terminal_id, token.username, business_date, opening_float_paise, now),
            )
        self._audit.record(token.username, "shift_open", f"shift={shift_id} float={opening_float_paise}")
        return Shift(
            shift_id=shift_id,
            terminal_id=self._config.terminal_id,
            operator=token.username,
            business_date=business_date,
            status="open",
            opening_float_paise=opening_float_paise,
            closing_cash_paise=None,
        )

    def close_shift(self, token: SessionToken, counted_cash_paise: int | None = None) -> ShiftCloseReport:
        """Close the open shift and store the counted cash and its difference from the expected cash.

        The totals are sales before returns; returns are reported separately.
        Raises ValueError if a return in this shift still waits for its refund.
        """
        self._auth.verify_token(token, required_roles=OPERATORS)
        shift = self.get_open_shift()
        if shift is None:
            raise ValueError(f"No open shift on terminal {self._config.terminal_id}.")

        if counted_cash_paise is not None and counted_cash_paise < 0:
            raise ValueError("Counted cash cannot be negative.")
        now = datetime.now(timezone.utc).isoformat()
        with self._db.transaction(immediate=True) as conn:
            if conn.execute(
                "SELECT 1 FROM sale_returns WHERE shift_id = ? AND status = 'pending_refund'", (shift.shift_id,)
            ).fetchone():
                raise ValueError("A return still waits for its refund. Finish it before closing the shift.")
            returns = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(total_paise), 0) FROM sale_returns WHERE shift_id = ?", (shift.shift_id,)
            ).fetchone()
            shift_agg = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(subtotal_paise), 0) AS sub,
                       COALESCE(SUM(cgst_paise), 0) AS cgst,
                       COALESCE(SUM(sgst_paise), 0) AS sgst,
                       COALESCE(SUM(igst_paise), 0) AS igst,
                       COALESCE(SUM(round_off_paise), 0) AS round_off,
                       COALESCE(SUM(total_paise), 0) AS tot
                FROM sales
                WHERE shift_id = ? AND status = 'committed'
                """,
                (shift.shift_id,),
            ).fetchone()
            day_agg = conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(total_paise), 0) AS tot
                FROM sales
                WHERE terminal_id = ? AND business_date = ? AND status = 'committed'
                """,
                (self._config.terminal_id, shift.business_date),
            ).fetchone()
            expected = expected_cash(conn, shift.shift_id)
            variance = None if counted_cash_paise is None else counted_cash_paise - expected
            closed = conn.execute(
                "UPDATE shifts SET status = 'closed', closing_cash_paise = ?, counted_cash_paise = ?, "
                "variance_paise = ?, closed_at = ? WHERE shift_id = ? AND status = 'open'",
                (expected, counted_cash_paise, variance, now, shift.shift_id),
            )
            if closed.rowcount != 1:
                raise ValueError("The shift was already closed.")
            enqueue_batch(
                conn,
                self._config.terminal_id,
                f"shift-{shift.shift_id}",
                {
                    "type": "shift",
                    "store_id": self._config.store_id,
                    "terminal_id": self._config.terminal_id,
                    "shift_id": shift.shift_id,
                    "business_date": shift.business_date,
                    "closed_at": now,
                    "sale_count": int(shift_agg["cnt"]),
                    "sales_paise": int(shift_agg["tot"]),
                    "return_count": returns[0],
                    "returns_paise": returns[1],
                    "opening_float_paise": shift.opening_float_paise,
                    "expected_cash_paise": expected,
                    "counted_cash_paise": counted_cash_paise,
                    "variance_paise": variance,
                },
            )

        closed_shift = Shift(
            shift_id=shift.shift_id,
            terminal_id=shift.terminal_id,
            operator=shift.operator,
            business_date=shift.business_date,
            status="closed",
            opening_float_paise=shift.opening_float_paise,
            closing_cash_paise=expected,
        )
        self._audit.record(
            token.username,
            "shift_close",
            f"shift={shift.shift_id} expected_cash={expected} variance={variance} day_total={int(day_agg['tot'])}",
        )
        return ShiftCloseReport(
            shift=closed_shift,
            committed_sale_count=int(shift_agg["cnt"]),
            shift_subtotal_paise=int(shift_agg["sub"]),
            shift_cgst_paise=int(shift_agg["cgst"]),
            shift_sgst_paise=int(shift_agg["sgst"]),
            shift_igst_paise=int(shift_agg["igst"]),
            shift_round_off_paise=int(shift_agg["round_off"]),
            shift_total_paise=int(shift_agg["tot"]),
            expected_cash_paise=expected,
            counted_cash_paise=counted_cash_paise,
            variance_paise=variance,
            shift_return_count=returns[0],
            shift_return_paise=returns[1],
            day_sale_count=int(day_agg["cnt"]),
            day_total_paise=int(day_agg["tot"]),
        )


def require_open_shift(conn: sqlite3.Connection, shift: Shift, terminal_id: str) -> None:
    """Check the stored shift, because the caller's Shift object can be out of date."""
    if not conn.execute(
        "SELECT 1 FROM shifts WHERE shift_id = ? AND terminal_id = ? AND business_date = ? AND status = 'open'",
        (shift.shift_id, terminal_id, shift.business_date),
    ).fetchone():
        raise ValueError("Cannot continue: the shift is not open on this terminal.")


def run_devices(
    audit: AuditLogger, printer: ReceiptPrinter, drawer: CashDrawer | None, document_no: str, receipt_text: str
) -> str:
    """Open the drawer, if one is given, and print a saved document.

    The money is already recorded, so a device failure is logged and returned as a warning.
    """
    failures = []
    actions = [("the receipt did not print", lambda: printer.print_receipt(receipt_text))]
    if drawer is not None:
        actions.insert(0, ("the cash drawer failed", drawer.open))
    for name, action in actions:
        try:
            action()
        except Exception as exc:
            failures.append(f"{name}: {exc}")
    warning = "; ".join(failures)
    if warning:
        audit.record("devices", "device_failure", f"document={document_no} {warning}", level="ERROR")
    return warning


class SaleService:
    """Crash-safe sale processor with split tenders, per-FY invoice numbering, and idempotency."""

    def __init__(
        self,
        db: DatabaseManager,
        auth: DBAuthManager,
        audit: AuditLogger,
        config: StoreConfig,
        cash_drawer: CashDrawer | None = None,
        printer: ReceiptPrinter | None = None,
        payment_terminal: PaymentTerminal | None = None,
        localization: LocalizationService | None = None,
    ) -> None:
        self._db = db
        self._auth = auth
        self._audit = audit
        self._config = config
        self._drawer = cash_drawer or SimulatedCashDrawer()
        self._printer = printer or SimulatedReceiptPrinter()
        self._payments = TenderProcessor(db, payment_terminal or SimulatedPaymentTerminal(), audit)
        self._localization = localization

    def _active_localization(self) -> StoreLocalization:
        if self._localization is not None:
            return self._localization.current()
        code = self._config.resolved_country
        profile = COUNTRY_PROFILES.get(code, COUNTRY_PROFILES["IN"])
        return StoreLocalization(profile=profile, fields=self._config.default_country_fields)

    def recover_incomplete_sales(self) -> int:
        """Void the payments of this terminal's uncommitted sales, then delete those sales.

        Returns the number of deleted sales. A sale whose payment cannot be voided is kept,
        so that the next recovery tries again.
        """
        with self._db.transaction() as conn:
            pending = conn.execute(
                "SELECT sale_id FROM sales WHERE status = 'pending_payment' AND terminal_id = ?",
                (self._config.terminal_id,),
            ).fetchall()
        removed = cancelled = 0
        for row in pending:
            try:
                self._payments.release(row["sale_id"])
            except RuntimeError:  # Already in the audit log.
                continue
            with self._db.transaction(immediate=True) as conn:
                manual = [
                    tender["status"]
                    for tender in conn.execute(
                        "SELECT status FROM sale_tenders WHERE sale_id = ? AND manual = 1", (row["sale_id"],)
                    )
                ]
                if manual:
                    # Refunded by hand. Keep the references, so that the same payment cannot pay another bill.
                    # Another process may have saved the sale since it was listed, so check its state again.
                    if all(status == "voided" for status in manual):
                        cancelled += conn.execute(
                            "UPDATE sales SET status = 'cancelled' WHERE sale_id = ? AND status = 'pending_payment'",
                            (row["sale_id"],),
                        ).rowcount
                    continue
                deleted = conn.execute(
                    "DELETE FROM sales WHERE sale_id = ? AND status = 'pending_payment'", (row["sale_id"],)
                ).rowcount
                if deleted:
                    conn.execute("DELETE FROM sale_tenders WHERE sale_id = ?", (row["sale_id"],))
                removed += deleted
        if cancelled:
            self._audit.record("recovery", "sale_cancelled", f"Cancelled {cancelled} sale(s) after a refund", level="WARNING")
        if removed:
            self._audit.record("recovery", "cleanup_pending_sales", f"Removed {removed} uncommitted sale(s)", level="WARNING")
        return removed

    def complete_cash_sale(
        self,
        token: SessionToken,
        shift: Shift,
        cart: Cart,
        tendered_paise: int,
        idempotency_key: str,
        before_commit_hook: Callable[[], None] | None = None,
    ) -> SaleReceipt:
        """Complete a sale that is paid with cash only. See complete_sale."""
        return self.complete_sale(
            token,
            shift,
            cart,
            [Tender(CASH, tendered_paise)],
            idempotency_key,
            before_commit_hook=before_commit_hook,
        )

    def complete_sale(
        self,
        token: SessionToken,
        shift: Shift,
        cart: Cart,
        tenders: list[Tender],
        idempotency_key: str,
        approval: SessionToken | None = None,
        before_commit_hook: Callable[[], None] | None = None,
    ) -> SaleReceipt:
        """Execute a crash-safe, idempotent sale with the cart's tax rules and an FY invoice.

        The committed sale, its invoice number, tenders, and IDC batch are saved in one transaction.
        If the sale fails, every electronic payment made for it is voided. A discounted cart needs
        the token of a supervisor or admin in approval, unless the operator has such a role.
        Repeating a committed idempotency_key returns the stored receipt.
        """
        self._auth.verify_token(token, required_roles=OPERATORS)
        if shift.status != "open":
            raise ValueError("Cannot process sale on a closed shift.")
        if not cart.items:
            raise ValueError("Cannot process an empty cart.")
        approved_by = self._auth.require_approver(token, approval, "A discount") if cart.discount_paise else None
        loc = self._active_localization()
        for tender in tenders:
            if tender.tender_type not in loc.profile.tenders:
                raise ValueError(f"Payment method '{tender.tender_type}' is not enabled for {loc.profile.name}.")
        applied, change_paise = apply_tenders(tenders, cart.total_paise)

        # 1. Idempotency check: if already committed, return the existing receipt without duplicating.
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM sales WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if existing and existing["status"] == "committed":
            return self._row_to_receipt(existing)
        if existing and existing["status"] == "cancelled":
            raise RuntimeError("This sale was cancelled after a refund. Clear the order and start a new sale.")
        applied = self._payments.with_references(applied, loc.upi_id)
        sale_id = existing["sale_id"] if existing else str(uuid.uuid4())
        if existing:
            self._payments.release_for_retry(sale_id, applied)  # Never charge again while an earlier charge is open.

        # 2. Record the pending sale and its tenders before any payment, so a crash can be recovered.
        items = [line.as_record() for line in cart.priced_lines()]
        self._save_pending(token, shift, cart, applied, items, sale_id, idempotency_key, is_new=not existing)

        try:
            self._payments.authorize(sale_id)
            # Optional hook for deterministic crash-mid-payment testing.
            if before_commit_hook is not None:
                before_commit_hook()
            receipt = self._commit(
                token, shift, cart, items, sale_id, idempotency_key, approved_by,
                tendered_paise=cart.total_paise + change_paise, change_paise=change_paise,
            )
        except Exception as exc:
            try:
                self._payments.release(sale_id)
            except PaymentHeld as held:
                raise PaymentHeld(f"{exc} {held}") from exc
            raise

        self._audit.record(
            token.username, "sale_committed", f"invoice={receipt.invoice_no} total={receipt.total_paise}"
        )
        if receipt.low_stock:
            self._audit.record("inventory", "low_stock", ", ".join(receipt.low_stock), level="WARNING")
        takes_cash = any(t.tender_type == CASH for t in applied)
        warning = run_devices(
            self._audit, self._printer, self._drawer if takes_cash else None, receipt.invoice_no, receipt.receipt_text
        )
        return replace(receipt, device_warning=warning)

    def _save_pending(
        self,
        token: SessionToken,
        shift: Shift,
        cart: Cart,
        tenders: list[Tender],
        items: list[dict],
        sale_id: str,
        idempotency_key: str,
        is_new: bool,
    ) -> None:
        with self._db.transaction(immediate=True) as conn:
            require_open_shift(conn, shift, self._config.terminal_id)
            if is_new:
                conn.execute(
                    """
                    INSERT INTO sales
                    (sale_id, idempotency_key, shift_id, terminal_id, business_date, operator, status,
                     subtotal_paise, cgst_paise, sgst_paise, total_paise, items_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending_payment', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sale_id,
                        idempotency_key,
                        shift.shift_id,
                        self._config.terminal_id,
                        shift.business_date,
                        token.username,
                        cart.subtotal_paise,
                        cart.cgst_paise,
                        cart.sgst_paise,
                        cart.total_paise,
                        json.dumps(items),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            self._payments.reserve(conn, sale_id, tenders)

    def _commit(
        self,
        token: SessionToken,
        shift: Shift,
        cart: Cart,
        items: list[dict],
        sale_id: str,
        idempotency_key: str,
        approved_by: str | None,
        tendered_paise: int,
        change_paise: int,
    ) -> SaleReceipt:
        """Allocate the invoice number, save the sale, settle its tenders, and queue IDC in one transaction."""
        loc = self._active_localization()
        fy = financial_year_for_date(shift.business_date, fy_start_month=loc.profile.fy_start_month)
        committed_at = datetime.now(timezone.utc).isoformat()
        with self._db.transaction(immediate=True) as conn:
            require_open_shift(conn, shift, self._config.terminal_id)
            invoice_no = allocate_document_no(conn, "invoice_sequences", fy, fy, self._config)
            tender_rows = conn.execute(
                "SELECT tender_type, amount_paise, approval_code FROM sale_tenders WHERE sale_id = ? ORDER BY rowid",
                (sale_id,),
            ).fetchall()
            receipt_text = self._render_receipt(
                invoice_no, shift.business_date, token.username, cart, tender_rows, change_paise, loc
            )
            # Rewrite cart and shift fields: a retry may follow a crash with a changed cart or a new shift.
            updated = conn.execute(
                """
                UPDATE sales
                SET invoice_no = ?, financial_year = ?, status = 'committed',
                    shift_id = ?, business_date = ?, operator = ?,
                    subtotal_paise = ?, cgst_paise = ?, sgst_paise = ?, igst_paise = ?,
                    round_off_paise = ?, round_off_applied = ?, total_paise = ?,
                    discount_paise = ?, discount_approved_by = ?, items_json = ?,
                    tendered_paise = ?, change_paise = ?, receipt_text = ?, committed_at = ?
                WHERE sale_id = ? AND terminal_id = ? AND status = 'pending_payment'
                """,
                (
                    invoice_no,
                    fy,
                    shift.shift_id,
                    shift.business_date,
                    token.username,
                    cart.subtotal_paise,
                    cart.cgst_paise,
                    cart.sgst_paise,
                    cart.igst_paise,
                    cart.round_off_paise,
                    int(cart.round_off),
                    cart.total_paise,
                    cart.discount_paise,
                    approved_by,
                    json.dumps(items),
                    tendered_paise,
                    change_paise,
                    receipt_text,
                    committed_at,
                    sale_id,
                    self._config.terminal_id,
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError(f"Sale {sale_id} is no longer pending; nothing was committed.")
            self._payments.settle(conn, sale_id)
            low_stock = move_stock(conn, items, -1, "sale", sale_id, token.username)
            create_kitchen_order(conn, sale_id, invoice_no, self._config.terminal_id, shift.business_date, items)
            enqueue_batch(
                conn,
                self._config.terminal_id,
                sale_id,
                {
                    "type": "sale",
                    "store_id": self._config.store_id,
                    "terminal_id": self._config.terminal_id,
                    "shift_id": shift.shift_id,
                    "business_date": shift.business_date,
                    "invoice_no": invoice_no,
                    "committed_at": committed_at,
                    "discount_paise": cart.discount_paise,
                    "subtotal_paise": cart.subtotal_paise,
                    "cgst_paise": cart.cgst_paise,
                    "sgst_paise": cart.sgst_paise,
                    "igst_paise": cart.igst_paise,
                    "round_off_paise": cart.round_off_paise,
                    "total_paise": cart.total_paise,
                    "tenders": [{"type": r["tender_type"], "amount_paise": r["amount_paise"]} for r in tender_rows],
                    "items": items,
                },
            )
            row = conn.execute("SELECT * FROM sales WHERE sale_id = ?", (sale_id,)).fetchone()
        return replace(self._row_to_receipt(row), low_stock=low_stock)

    def reprint(self, token: SessionToken, invoice_no: str | None = None) -> str:
        """Print a stored receipt again and return its text. Without invoice_no, use the terminal's last sale."""
        self._auth.verify_token(token, required_roles=OPERATORS)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT invoice_no, receipt_text FROM sales WHERE terminal_id = ? AND status = 'committed' "
                "AND (? IS NULL OR invoice_no = ?) ORDER BY committed_at DESC LIMIT 1",
                (self._config.terminal_id, invoice_no, invoice_no),
            ).fetchone()
        if not row:
            raise ValueError(f"No sale found for invoice {invoice_no}." if invoice_no else "No sale to reprint.")
        text = "*** DUPLICATE ***".center(RECEIPT_WIDTH) + "\n" + row["receipt_text"]
        self._printer.print_receipt(text)
        self._audit.record(token.username, "receipt_reprint", f"invoice={row['invoice_no']}")
        return text

    def _render_receipt(
        self,
        invoice_no: str,
        business_date: str,
        operator: str,
        cart: Cart,
        tenders: list[sqlite3.Row],
        change_paise: int,
        loc: StoreLocalization | None = None,
    ) -> str:
        loc = loc or self._active_localization()
        profile = loc.profile
        w = RECEIPT_WIDTH
        fmt = lambda p: format_money(p, profile.currency_code)

        def amount(label: str, paise: int) -> str:
            return f"{label:<24} {fmt(paise):>17}"

        header = build_receipt_header(profile, loc.fields, self._config.receipt_header)
        lines = [
            "=" * w,
            *receipt_title(header, "TAX INVOICE"),
            f"Store: {self._config.store_id}  Till: {self._config.device_number}",
            f"Invoice: {invoice_no}  Date: {business_date}",
            f"Cashier: {operator}",
            "-" * w,
        ]
        for item in cart.priced_lines():
            lines.append(f"{item.name[:24]:<24} x{item.quantity:<2} {fmt(item.gross_paise):>13}")
            if item.hsn_code:
                lines.append(f"  HSN: {item.hsn_code}")
            lines.extend(f"  + {modifier.name}" for modifier in item.modifiers)
            lines.extend(f"  - {component.quantity} {component.name}" for component in item.components)
            if item.discount_paise:
                lines.append(amount("  Discount", -item.discount_paise))
            if cart.tax_system == "igst":
                lines.append(f"  IGST {item.gst_rate_bps / 100:.1f}% ({fmt(item.igst_paise)})")
            elif profile.tax_system == "single":
                lines.append(f"  {profile.tax_name} {item.gst_rate_bps / 100:.1f}% ({fmt(item.tax_paise)})")
            else:
                lines.append(
                    f"  {profile.tax_name} {item.gst_rate_bps / 100:.1f}% (CGST {fmt(item.cgst_paise)} + SGST {fmt(item.sgst_paise)})"
                )
        lines.append("-" * w)
        lines.append(amount("Subtotal (Excl. Tax):", cart.subtotal_paise))
        if cart.tax_system == "igst":
            lines.append(amount("IGST:", cart.igst_paise))
        elif profile.tax_system == "single":
            lines.append(amount(f"{profile.tax_name}:", cart.tax_paise))
        else:
            lines.append(amount("CGST:", cart.cgst_paise))
            lines.append(amount("SGST:", cart.sgst_paise))
        if cart.round_off_paise:
            lines.append(amount("Round Off:", cart.round_off_paise))
        lines.append(amount("TOTAL:", cart.total_paise))
        for tender in tenders:
            if tender["tender_type"] == CASH:
                lines.append(amount("Cash Tendered:", tender["amount_paise"] + change_paise))
            else:
                lines += tender_lines(tender["tender_type"], tender["approval_code"], tender["amount_paise"], amount)
        lines.append(amount("Change Due:", change_paise))
        lines.append("=" * w)
        return "\n".join(lines)

    @staticmethod
    def _row_to_receipt(row: object) -> SaleReceipt:
        return SaleReceipt(
            sale_id=row["sale_id"],  # type: ignore[index]
            idempotency_key=row["idempotency_key"],  # type: ignore[index]
            invoice_no=row["invoice_no"],  # type: ignore[index]
            financial_year=row["financial_year"],  # type: ignore[index]
            subtotal_paise=int(row["subtotal_paise"]),  # type: ignore[index]
            cgst_paise=int(row["cgst_paise"]),  # type: ignore[index]
            sgst_paise=int(row["sgst_paise"]),  # type: ignore[index]
            igst_paise=int(row["igst_paise"]),  # type: ignore[index]
            round_off_paise=int(row["round_off_paise"]),  # type: ignore[index]
            total_paise=int(row["total_paise"]),  # type: ignore[index]
            tendered_paise=int(row["tendered_paise"]),  # type: ignore[index]
            change_paise=int(row["change_paise"]),  # type: ignore[index]
            receipt_text=row["receipt_text"],  # type: ignore[index]
        )

"""Voids and returns. The original sale is never changed; each reversal is a credit note."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.localization import (
    COUNTRY_PROFILES,
    LocalizationService,
    StoreLocalization,
    build_receipt_header,
    format_money,
)
from ..core.logging_audit import AuditLogger
from ..core.security import OPERATORS, DBAuthManager, SessionToken
from ..peripherals.hal import CashDrawer, PaymentTerminal, PeripheralError, PeripheralErrorCode, ReceiptPrinter
from ..transfer.client import enqueue_batch
from .cart import round_to_unit
from .inventory import move_stock
from .kitchen import cancel_kitchen_order
from .payments import CASH, clean_reference, tender_lines
from .register import (
    RECEIPT_WIDTH,
    Shift,
    allocate_document_no,
    financial_year_for_date,
    format_inr,
    receipt_title,
    require_open_shift,
    run_devices,
)

AMOUNT_FIELDS = ("discount_paise", "subtotal_paise", "cgst_paise", "sgst_paise", "igst_paise")


@dataclass(frozen=True)
class RefundDue:
    """Refund that staff must make outside MeridianPOS and then confirm with its reference."""

    refund_id: str
    tender_type: str
    amount_paise: int
    paid_reference: str


@dataclass(frozen=True)
class CreditNote:
    """Void or return. While refunds_due is not empty it is not committed and has no credit note number."""

    return_id: str
    credit_note_no: str
    kind: str
    total_paise: int
    cash_refund_paise: int
    receipt_text: str
    device_warning: str = ""
    refunds_due: tuple[RefundDue, ...] = ()


def _line_id(item: dict[str, Any]) -> str:
    return item.get("line_id") or item["sku"]  # Sales from schema version 1 have no line_id.


def _charged(amounts: dict[str, int]) -> int:
    """Return what the customer paid for these amounts, before any round-off."""
    return amounts["subtotal_paise"] + amounts["cgst_paise"] + amounts["sgst_paise"] + amounts["igst_paise"]


class ReturnService:
    """Refunds sold items to the original payment types, electronic payments first and cash last.

    A refund cannot be undone, so a return that was interrupted is finished, not cancelled.
    Each refund has its own ID, and the payment terminal makes a repeated refund ID only once.

    Refunds of payments that staff confirmed by hand wait for confirm_refunds(). Nothing else may
    confirm them, because only staff can see whether the money went back.
    """

    def __init__(
        self,
        db: DatabaseManager,
        auth: DBAuthManager,
        audit: AuditLogger,
        config: StoreConfig,
        cash_drawer: CashDrawer,
        printer: ReceiptPrinter,
        payment_terminal: PaymentTerminal,
        localization: LocalizationService | None = None,
    ) -> None:
        self._db = db
        self._auth = auth
        self._audit = audit
        self._config = config
        self._drawer = cash_drawer
        self._printer = printer
        self._terminal = payment_terminal
        self._localization = localization

    def _active_localization(self) -> StoreLocalization:
        if self._localization is not None:
            return self._localization.current()
        code = self._config.resolved_country
        profile = COUNTRY_PROFILES.get(code, COUNTRY_PROFILES["IN"])
        return StoreLocalization(profile=profile, fields=self._config.default_country_fields)

    def return_items(
        self,
        token: SessionToken,
        shift: Shift,
        invoice_no: str,
        quantities: dict[str, int],
        reason: str,
        idempotency_key: str,
        approval: SessionToken | None = None,
    ) -> CreditNote:
        """Return some or all items of a sale. quantities maps line IDs to returned quantities."""
        return self._reverse(token, shift, invoice_no, quantities, reason, idempotency_key, approval, "return")

    def void_sale(
        self,
        token: SessionToken,
        shift: Shift,
        invoice_no: str,
        reason: str,
        idempotency_key: str,
        approval: SessionToken | None = None,
    ) -> CreditNote:
        """Reverse a whole sale of the current business date and terminal."""
        return self._reverse(token, shift, invoice_no, None, reason, idempotency_key, approval, "void")

    def returnable(self, invoice_no: str) -> dict[str, Any]:
        """Return a sale's lines with the quantity that can still be returned."""
        with self._db.transaction() as conn:
            sale = self._find_sale(conn, invoice_no)
            returned = self._already_returned(conn, sale["sale_id"])
        lines = [
            {
                "line_id": _line_id(item),
                "name": item["name"],
                "modifiers": [modifier["name"] for modifier in item.get("modifiers", [])],
                "quantity": item["qty"],
                "returnable": item["qty"] - returned.get(_line_id(item), {"qty": 0})["qty"],
            }
            for item in json.loads(sale["items_json"])
        ]
        return {
            "invoice_no": sale["invoice_no"],
            "business_date": sale["business_date"],
            "total_paise": sale["total_paise"],
            "lines": lines,
        }

    @staticmethod
    def _find_sale(conn: sqlite3.Connection, invoice_no: str) -> sqlite3.Row:
        sale = conn.execute(
            "SELECT * FROM sales WHERE invoice_no = ? AND status = 'committed'", (invoice_no,)
        ).fetchone()
        if not sale:
            raise ValueError(f"No sale found for invoice {invoice_no}.")
        return sale

    def _reverse(
        self,
        token: SessionToken,
        shift: Shift,
        invoice_no: str,
        quantities: dict[str, int] | None,
        reason: str,
        idempotency_key: str,
        approval: SessionToken | None,
        kind: str,
    ) -> CreditNote:
        self._auth.verify_token(token, required_roles=OPERATORS)
        approved_by = self._auth.require_approver(token, approval, f"A {kind}")
        if not reason.strip():
            raise ValueError("A reason is required.")
        with self._db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT return_id, status FROM sale_returns WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing:
                return_id = existing["return_id"]
            else:
                require_open_shift(conn, shift, self._config.terminal_id)
                return_id = self._save_pending(
                    conn, token, shift, invoice_no, quantities, reason.strip(), idempotency_key, approved_by, kind
                )
        if existing and existing["status"] == "committed":
            return self._load(return_id)
        return self._finish(return_id, resumed=existing is not None)

    def pending_returns(self) -> list[dict[str, Any]]:
        """Return this terminal's returns that wait for refunds confirmed by hand, oldest first."""
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT return_id, kind, sales.invoice_no, sale_returns.total_paise, sale_returns.created_at "
                "FROM sale_returns JOIN sales USING (sale_id) "
                "WHERE sale_returns.status = 'pending_refund' AND sale_returns.terminal_id = ? ORDER BY sale_returns.rowid",
                (self._config.terminal_id,),
            ).fetchall()
            pending = [{**dict(row), "refunds_due": self._refunds_due(conn, row["return_id"])} for row in rows]
        return [item for item in pending if item["refunds_due"]]

    @staticmethod
    def _refunds_due(conn: sqlite3.Connection, return_id: str) -> tuple[RefundDue, ...]:
        rows = conn.execute(
            "SELECT refund_id, return_tenders.tender_type, return_tenders.amount_paise, sale_tenders.approval_code "
            "FROM return_tenders JOIN sale_tenders ON tender_id = sale_tender_id "
            "WHERE return_id = ? AND return_tenders.manual = 1 AND return_tenders.status = 'refunding' "
            "ORDER BY return_tenders.rowid",
            (return_id,),
        )
        return tuple(RefundDue(*row) for row in rows)

    def confirm_refunds(self, token: SessionToken, return_id: str, references: dict[str, str]) -> CreditNote:
        """Record the refunds that staff made outside MeridianPOS, and issue the credit note.

        references maps each refund ID to the reference of the refund. Raises ValueError unless it
        covers every refund that is still due.
        """
        self._auth.verify_token(token, required_roles=OPERATORS)
        with self._db.transaction(immediate=True) as conn:
            row = self._own_return(conn, return_id)
            if row["status"] != "committed":
                due = {refund.refund_id for refund in self._refunds_due(conn, return_id)}
                if due != set(references):
                    raise ValueError("Enter the reference of every refund.")
                for refund_id, reference in references.items():
                    conn.execute(
                        "UPDATE return_tenders SET status = 'refunded', approval_code = ? WHERE refund_id = ?",
                        (clean_reference(reference), refund_id),
                    )
        if row["status"] == "committed":
            return self._load(return_id)
        self._audit.record(token.username, "refund_confirmed", f"return={return_id} refunds={len(references)}")
        return self._finish(return_id, resumed=True)

    def cancel_return(self, token: SessionToken, return_id: str, approval: SessionToken | None = None) -> None:
        """Drop a return that waits for its refund, as long as no money was refunded electronically."""
        self._auth.verify_token(token, required_roles=OPERATORS)
        approved_by = self._auth.require_approver(token, approval, "Cancelling a return")
        with self._db.transaction(immediate=True) as conn:
            row = self._own_return(conn, return_id)
            refunded = conn.execute(
                "SELECT 1 FROM return_tenders WHERE return_id = ? AND tender_type <> ? "
                "AND (status <> 'refunding' OR manual = 0)",
                (return_id, CASH),
            ).fetchone()
            if row["status"] != "pending_refund" or refunded or not self._refunds_due(conn, return_id):
                raise RuntimeError("This return can no longer be cancelled.")
            self._delete(conn, return_id)
        self._audit.record(token.username, "return_cancelled", f"return={return_id} approved_by={approved_by}")

    def _own_return(self, conn: sqlite3.Connection, return_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT status FROM sale_returns WHERE return_id = ? AND terminal_id = ?", (return_id, self._config.terminal_id)
        ).fetchone()
        if row is None:
            raise ValueError("This return does not exist on this terminal.")
        return row

    def _save_pending(
        self,
        conn: sqlite3.Connection,
        token: SessionToken,
        shift: Shift,
        invoice_no: str,
        quantities: dict[str, int] | None,
        reason: str,
        idempotency_key: str,
        approved_by: str,
        kind: str,
    ) -> str:
        sale = self._find_sale(conn, invoice_no)
        sold = {_line_id(item): item for item in json.loads(sale["items_json"])}
        returned = self._already_returned(conn, sale["sale_id"])
        if quantities is None:
            if returned:
                raise ValueError(f"Invoice {invoice_no} already has a return. Return the remaining items instead.")
            if (sale["terminal_id"], sale["business_date"]) != (self._config.terminal_id, shift.business_date):
                raise ValueError("Only a sale of this terminal and business date can be voided. Use a return.")
            quantities = {line_id: item["qty"] for line_id, item in sold.items()}
        if not quantities:
            raise ValueError("Choose at least one item to return.")

        items = [self._return_line(sold, returned, line_id, qty) for line_id, qty in quantities.items()]
        amounts = {name: sum(item[name] for item in items) for name in AMOUNT_FIELDS}
        exact = _charged(amounts)
        round_off = 0
        if sale["round_off_applied"]:
            # Round the running total, so that all returns together equal the rounded sale.
            before = sum(_charged(line) for line in returned.values())
            round_off = round_to_unit(before + exact) - round_to_unit(before) - exact
        total = exact + round_off
        return_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO sale_returns
            (return_id, idempotency_key, sale_id, kind, shift_id, terminal_id, business_date, operator, approved_by,
             reason, status, subtotal_paise, cgst_paise, sgst_paise, igst_paise, round_off_paise, total_paise,
             items_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_refund', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                return_id,
                idempotency_key,
                sale["sale_id"],
                kind,
                shift.shift_id,
                self._config.terminal_id,
                shift.business_date,
                token.username,
                approved_by,
                reason,
                amounts["subtotal_paise"],
                amounts["cgst_paise"],
                amounts["sgst_paise"],
                amounts["igst_paise"],
                round_off,
                total,
                json.dumps(items),
                now,
            ),
        )
        self._plan_refunds(conn, return_id, sale["sale_id"], total, now)
        return return_id

    @staticmethod
    def _already_returned(conn: sqlite3.Connection, sale_id: str) -> dict[str, dict[str, int]]:
        """Return quantity and amounts per line of earlier returns, including unfinished ones."""
        totals: dict[str, dict[str, int]] = {}
        for row in conn.execute("SELECT items_json FROM sale_returns WHERE sale_id = ?", (sale_id,)):
            for item in json.loads(row["items_json"]):
                line = totals.setdefault(item["line_id"], dict.fromkeys(("qty", *AMOUNT_FIELDS), 0))
                for name in line:
                    line[name] += item.get(name, 0)
        return totals

    @staticmethod
    def _return_line(
        sold: dict[str, dict[str, Any]], returned: dict[str, dict[str, int]], line_id: str, quantity: int
    ) -> dict[str, Any]:
        if line_id not in sold:
            raise ValueError(f"{line_id} is not on this invoice.")
        item = sold[line_id]
        before = returned.get(line_id, dict.fromkeys(("qty", *AMOUNT_FIELDS), 0))
        remaining = item["qty"] - before["qty"]
        if not 1 <= quantity <= remaining:
            raise ValueError(f"{line_id}: {remaining} can be returned.")
        # Earlier parts are rounded down. The last part takes the remainder, so all parts equal the sale.
        amounts = {
            name: item.get(name, 0) - before[name]
            if quantity == remaining
            else item.get(name, 0) * quantity // item["qty"]
            for name in AMOUNT_FIELDS
        }
        return {**item, **amounts, "line_id": line_id, "qty": quantity}

    def _plan_refunds(
        self, conn: sqlite3.Connection, return_id: str, sale_id: str, total: int, now: str
    ) -> None:
        tenders = conn.execute(
            """
            SELECT tender_id, tender_type, manual,
                   amount_paise - (SELECT COALESCE(SUM(amount_paise), 0) FROM return_tenders
                                   WHERE sale_tender_id = tender_id) AS refundable
            FROM sale_tenders WHERE sale_id = ? AND status = 'settled'
            ORDER BY tender_type = ?, rowid
            """,
            (sale_id, CASH),
        ).fetchall()
        left = total
        for tender in tenders:
            amount = min(left, tender["refundable"])
            if amount == 0:
                continue
            left -= amount
            is_cash = tender["tender_type"] == CASH
            by_hand = not is_cash and (tender["manual"] or not self._terminal.confirms_payments)
            conn.execute(
                "INSERT INTO return_tenders (refund_id, return_id, sale_tender_id, tender_type, amount_paise, status, "
                "manual, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    return_id,
                    tender["tender_id"],
                    tender["tender_type"],
                    amount,
                    "refunded" if is_cash else "refunding",
                    int(by_hand),
                    now,
                ),
            )
        if left:
            raise ValueError("The sale's payments do not cover this refund.")

    def finish_pending_returns(self) -> tuple[int, int]:
        """Finish this terminal's interrupted returns, except those that need confirm_refunds().

        Returns (finished, still pending).
        """
        with self._db.transaction() as conn:
            pending = conn.execute(
                "SELECT return_id FROM sale_returns WHERE status = 'pending_refund' AND terminal_id = ?",
                (self._config.terminal_id,),
            ).fetchall()
            by_hand = {row["return_id"] for row in pending if self._refunds_due(conn, row["return_id"])}
        finished = 0
        for row in pending:
            if row["return_id"] in by_hand:  # Only staff know whether this money went back.
                continue
            try:
                self._finish(row["return_id"], resumed=True)
                finished += 1
            except (PeripheralError, RuntimeError) as exc:
                self._audit.record("recovery", "return_pending", f"return={row['return_id']} {exc}", level="ERROR")
        return finished, len(pending) - finished

    def _finish(self, return_id: str, resumed: bool = False) -> CreditNote:
        with self._db.transaction() as conn:
            refunds = conn.execute(
                "SELECT refund_id, sale_tender_id, amount_paise, status FROM return_tenders "
                "WHERE return_id = ? AND tender_type <> ? ORDER BY rowid",
                (return_id, CASH),
            ).fetchall()
            due = self._refunds_due(conn, return_id)
        if due:
            return replace(self._load(return_id), refunds_due=due)
        nothing_refunded = not resumed and all(row["status"] == "refunding" for row in refunds)
        for row in refunds:
            if row["status"] == "refunded":
                continue
            try:
                code = self._terminal.refund(row["amount_paise"], row["sale_tender_id"], row["refund_id"])
            except PeripheralError as exc:
                if nothing_refunded and exc.code in (PeripheralErrorCode.DECLINED, PeripheralErrorCode.WRONG_STATE):
                    self._cancel(return_id)
                    raise
                raise RuntimeError(f"The return is saved but the refund is not confirmed ({exc}). Finish it later.") from exc
            nothing_refunded = False
            with self._db.transaction(immediate=True) as conn:
                conn.execute(
                    "UPDATE return_tenders SET status = 'refunded', approval_code = ? WHERE refund_id = ?",
                    (code, row["refund_id"]),
                )
        self._commit(return_id)
        note = self._load(return_id)
        with self._db.transaction() as conn:
            people = conn.execute(
                "SELECT operator, approved_by FROM sale_returns WHERE return_id = ?", (return_id,)
            ).fetchone()
        self._audit.record(
            people["operator"],
            "credit_note",
            f"credit_note={note.credit_note_no} kind={note.kind} total={note.total_paise} "
            f"approved_by={people['approved_by']}",
        )
        warning = run_devices(
            self._audit,
            self._printer,
            self._drawer if note.cash_refund_paise else None,
            note.credit_note_no,
            note.receipt_text,
        )
        return replace(note, device_warning=warning)

    def _cancel(self, return_id: str) -> None:
        with self._db.transaction(immediate=True) as conn:
            self._delete(conn, return_id)

    @staticmethod
    def _delete(conn: sqlite3.Connection, return_id: str) -> None:
        conn.execute("DELETE FROM return_tenders WHERE return_id = ?", (return_id,))
        conn.execute("DELETE FROM sale_returns WHERE return_id = ? AND status = 'pending_refund'", (return_id,))

    def _commit(self, return_id: str) -> None:
        """Number the credit note, restore stock, and queue IDC in one transaction."""
        committed_at = datetime.now(timezone.utc).isoformat()
        loc = self._active_localization()
        with self._db.transaction(immediate=True) as conn:
            row = conn.execute(
                "SELECT sale_returns.*, sales.invoice_no FROM sale_returns JOIN sales USING (sale_id) "
                "WHERE return_id = ? AND sale_returns.status = 'pending_refund'",
                (return_id,),
            ).fetchone()
            if row is None:  # Another process finished it.
                return
            fy = financial_year_for_date(row["business_date"], fy_start_month=loc.profile.fy_start_month)
            credit_note_no = allocate_document_no(
                conn, "credit_note_sequences", f"CN{fy[2:]}", fy, self._config
            )
            items = json.loads(row["items_json"])
            tenders = conn.execute(
                "SELECT tender_type, amount_paise, approval_code FROM return_tenders WHERE return_id = ? ORDER BY rowid",
                (return_id,),
            ).fetchall()
            conn.execute(
                "UPDATE sale_returns SET status = 'committed', credit_note_no = ?, financial_year = ?, "
                "receipt_text = ?, committed_at = ? WHERE return_id = ?",
                (credit_note_no, fy, self._render(row, credit_note_no, items, tenders, loc), committed_at, return_id),
            )
            move_stock(conn, items, 1, row["kind"], return_id, row["operator"])
            if row["kind"] == "void":
                cancel_kitchen_order(conn, row["sale_id"])
            enqueue_batch(
                conn,
                self._config.terminal_id,
                return_id,
                {
                    "type": row["kind"],
                    "store_id": self._config.store_id,
                    "terminal_id": self._config.terminal_id,
                    "shift_id": row["shift_id"],
                    "business_date": row["business_date"],
                    "credit_note_no": credit_note_no,
                    "invoice_no": row["invoice_no"],
                    "committed_at": committed_at,
                    "subtotal_paise": row["subtotal_paise"],
                    "cgst_paise": row["cgst_paise"],
                    "sgst_paise": row["sgst_paise"],
                    "igst_paise": row["igst_paise"],
                    "round_off_paise": row["round_off_paise"],
                    "total_paise": row["total_paise"],
                    "tenders": [{"type": t["tender_type"], "amount_paise": t["amount_paise"]} for t in tenders],
                    "items": items,
                },
            )

    def _render(
        self,
        row: sqlite3.Row,
        credit_note_no: str,
        items: list[dict],
        tenders: list[sqlite3.Row],
        loc: StoreLocalization | None = None,
    ) -> str:
        loc = loc or self._active_localization()
        profile = loc.profile
        w = RECEIPT_WIDTH
        fmt = lambda p: format_money(p, profile.currency_code)

        def amount(label: str, paise: int) -> str:
            return f"{label:<24} {fmt(paise):>17}"

        title = "VOID" if row["kind"] == "void" else "RETURN"
        header = build_receipt_header(profile, loc.fields, self._config.receipt_header)
        lines = [
            "=" * w,
            *receipt_title(header, f"CREDIT NOTE ({title})"),
            f"Store: {self._config.store_id}  Till: {self._config.device_number}",
            f"Credit note: {credit_note_no}",
            f"Date: {row['business_date']}  Invoice: {row['invoice_no']}",
            f"Cashier: {row['operator']}  Approved: {row['approved_by']}",
            f"Reason: {row['reason']}",
            "-" * w,
        ]
        lines += [f"{i['name'][:24]:<24} x{i['qty']:<2} {fmt(i['subtotal_paise']):>13}" for i in items]
        lines += [
            "-" * w,
            amount("Subtotal (Excl. Tax):", row["subtotal_paise"]),
        ]
        if row["igst_paise"]:
            lines.append(amount("IGST:", row["igst_paise"]))
        elif profile.tax_system == "single":
            lines.append(amount(f"{profile.tax_name}:", row["cgst_paise"] + row["sgst_paise"]))
        else:
            lines.append(amount("CGST:", row["cgst_paise"]))
            lines.append(amount("SGST:", row["sgst_paise"]))
        if row["round_off_paise"]:
            lines.append(amount("Round Off:", row["round_off_paise"]))
        lines.append(amount("TOTAL REFUND:", row["total_paise"]))
        for tender in tenders:
            lines += tender_lines(tender["tender_type"], tender["approval_code"], tender["amount_paise"], amount)
        lines.append("=" * w)
        return "\n".join(lines)

    def _load(self, return_id: str) -> CreditNote:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM sale_returns WHERE return_id = ?", (return_id,)).fetchone()
            cash = conn.execute(
                "SELECT COALESCE(SUM(amount_paise), 0) FROM return_tenders WHERE return_id = ? AND tender_type = ?",
                (return_id, CASH),
            ).fetchone()[0]
        return CreditNote(
            return_id=return_id,
            credit_note_no=row["credit_note_no"] or "",
            kind=row["kind"],
            total_paise=row["total_paise"],
            cash_refund_paise=cash,
            receipt_text=row["receipt_text"],
        )

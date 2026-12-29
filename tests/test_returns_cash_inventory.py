"""Tests for voids, returns, cash movements, counted shift close, and stock."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from meridian_pos.core import DatabaseManager, SecurityError
from meridian_pos.peripherals import PeripheralError, PeripheralErrorCode, SimulatedPaymentTerminal
from meridian_pos.runtime import Discount, Tender, build_services

from .support import CONFIG_PATH, DAY, ROOT, SECRET, SaleTestCase

OFFLINE = PeripheralError(PeripheralErrorCode.TIMEOUT, "offline")
DECLINED = PeripheralError(PeripheralErrorCode.DECLINED, "declined")


class TestReturns(SaleTestCase):
    def refund(self, invoice_no: str, lines: dict[str, int], key: str = "r1", **kwargs):
        kwargs.setdefault("approval", self.boss)
        return self.pos.returns.return_items(self.cashier, self.shift, invoice_no, lines, "cold food", key, **kwargs)

    def test_partial_returns_add_up_exactly_to_the_sale(self) -> None:
        cart = self.cart(("BGR", 3), ("COLA", 1))
        cart.discount_order(Discount.fixed(1001))
        sale = self.sell(cart, [Tender("cash", 60000)], approval=self.boss)
        first = self.refund(sale.invoice_no, {"BGR": 1}, "r1")
        second = self.refund(sale.invoice_no, {"BGR": 2, "COLA": 1}, "r2")
        self.assertEqual((first.credit_note_no, second.credit_note_no), ("CN26-27/000001", "CN26-27/000002"))
        self.assertEqual(first.total_paise + second.total_paise, sale.total_paise)
        self.assertIn(sale.invoice_no, first.receipt_text)
        [sale_row] = self.rows("SELECT subtotal_paise, cgst_paise, sgst_paise, total_paise, status FROM sales")
        [returned] = self.rows(
            "SELECT SUM(subtotal_paise), SUM(cgst_paise), SUM(sgst_paise), SUM(total_paise), 'committed' FROM sale_returns"
        )
        self.assertEqual(sale_row, returned)

    def test_cannot_return_more_than_sold(self) -> None:
        sale = self.sell(self.cart(("BGR", 2)), [Tender("cash", 30000)])
        self.refund(sale.invoice_no, {"BGR": 1})
        for lines in ({"BGR": 2}, {"COLA": 1}, {"BGR": 0}, {"BGR": -1}, {}):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                self.refund(sale.invoice_no, lines, "r2")
        with self.assertRaises(ValueError):
            self.refund("FY26-27/999999", {"BGR": 1}, "r3")
        with self.assertRaises(ValueError):
            self.pos.returns.return_items(self.boss, self.shift, sale.invoice_no, {"BGR": 1}, "  ", "r4")

    def test_supervisor_is_required(self) -> None:
        sale = self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)])
        for approval in (None, self.cashier):
            with self.assertRaises(SecurityError):
                self.refund(sale.invoice_no, {"BGR": 1}, approval=approval)
            with self.assertRaises(SecurityError):
                self.pos.returns.void_sale(self.cashier, self.shift, sale.invoice_no, "x", "v1", approval=approval)
        self.assertEqual(self.rows("SELECT * FROM sale_returns"), [])
        self.pos.returns.void_sale(self.boss, self.shift, sale.invoice_no, "x", "v1")
        self.assertEqual(self.rows("SELECT kind, approved_by FROM sale_returns"), [("void", "boss1")])

    def test_audit_log_names_cashier_and_approver(self) -> None:
        def events() -> list[tuple[str, str]]:
            return [(e["actor"], e["detail"]) for e in self.pos.audit.query() if e["action"] == "credit_note"]

        sale = self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)])
        self.pos.returns.void_sale(self.cashier, self.shift, sale.invoice_no, "x", "v1", approval=self.boss)
        self.assertEqual(
            events(), [("cash1", "credit_note=CN26-27/000001 kind=void total=12600 approved_by=boss1")]
        )
        # A refund that is finished later still names the people who made it.
        sale = self.sell(self.cart(("BGR", 1)), [Tender("card", 12600)], "k2")
        with mock.patch.object(self.terminal, "refund", side_effect=OFFLINE), self.assertRaises(RuntimeError):
            self.refund(sale.invoice_no, {"BGR": 1})
        self.pos.returns.finish_pending_returns()
        self.assertEqual(
            events()[0], ("cash1", "credit_note=CN26-27/000002 kind=return total=12600 approved_by=boss1")
        )

    def test_same_key_returns_same_credit_note(self) -> None:
        sale = self.sell(self.cart(("BGR", 2)), [Tender("cash", 30000)])
        first = self.refund(sale.invoice_no, {"BGR": 1})
        self.assertEqual(self.refund(sale.invoice_no, {"BGR": 1}).credit_note_no, first.credit_note_no)
        self.assertEqual(len(self.rows("SELECT * FROM sale_returns")), 1)
        self.assertEqual(len(self.rows("SELECT * FROM idc_queue")), 2)

    def test_void_rules(self) -> None:
        sale = self.sell(self.cart(("BGR", 2)), [Tender("cash", 30000)])
        self.refund(sale.invoice_no, {"BGR": 1})
        with self.assertRaises(ValueError):  # Partly returned already.
            self.pos.returns.void_sale(self.boss, self.shift, sale.invoice_no, "x", "v1")
        other = self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)], "k2")
        self.pos.shifts.close_shift(self.cashier)
        self.shift = self.pos.shifts.open_shift(self.cashier, "2026-12-28", 0)
        with self.assertRaises(ValueError):  # The sale belongs to an earlier date.
            self.pos.returns.void_sale(self.boss, self.shift, other.invoice_no, "x", "v2")
        self.assertEqual(self.refund(other.invoice_no, {"BGR": 1}, "r9").total_paise, 12600)

    def test_refund_goes_to_original_payment_and_cash_last(self) -> None:
        sale = self.sell(self.cart(("BGR", 2)), [Tender("card", 10000), Tender("cash", 15200)])
        first = self.refund(sale.invoice_no, {"BGR": 1}, "r1")
        self.assertEqual(first.cash_refund_paise, 2600)
        second = self.refund(sale.invoice_no, {"BGR": 1}, "r2")
        self.assertEqual(second.cash_refund_paise, 12600)
        self.assertEqual(self.terminal.refunded_total(), 10000)
        self.assertEqual(self.pos.shifts.close_shift(self.cashier).expected_cash_paise, 0)

    def test_declined_refund_changes_nothing(self) -> None:
        sale = self.sell(self.cart(("BGR", 1)), [Tender("card", 12600)])
        with mock.patch.object(self.terminal, "refund", side_effect=DECLINED), self.assertRaises(PeripheralError):
            self.refund(sale.invoice_no, {"BGR": 1})
        self.assertEqual(self.rows("SELECT * FROM sale_returns"), [])
        self.assertEqual(self.rows("SELECT * FROM return_tenders"), [])

    def test_unknown_refund_result_blocks_close_and_finishes_later(self) -> None:
        sale = self.sell(self.cart(("BGR", 1)), [Tender("card", 12600)])
        with mock.patch.object(self.terminal, "refund", side_effect=OFFLINE):
            with self.assertRaises(RuntimeError):
                self.refund(sale.invoice_no, {"BGR": 1})
            self.assertEqual(self.pos.returns.finish_pending_returns(), (0, 1))
        with self.assertRaises(ValueError):
            self.pos.shifts.close_shift(self.cashier)
        with self.assertRaises(ValueError):
            self.refund(sale.invoice_no, {"BGR": 1}, "another-key")
        self.assertEqual(self.pos.returns.finish_pending_returns(), (1, 0))
        self.assertEqual(self.terminal.refunded_total(), 12600)
        self.pos.shifts.close_shift(self.cashier)

    def test_kill_after_card_refund_refunds_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = f"""
import os, sys
sys.path.insert(0, {str(ROOT)!r})
from pathlib import Path
from meridian_pos.core import DatabaseManager, Role, load_store_config
from meridian_pos.peripherals import SimulatedPaymentTerminal
from meridian_pos.runtime import Cart, Tender, build_services
db = DatabaseManager({tmp!r} + "/pos.db")
terminal = SimulatedPaymentTerminal(state_path=Path({tmp!r}) / "terminal.json")
pos = build_services(db, load_store_config({str(CONFIG_PATH)!r}), {SECRET!r}, payment_terminal=terminal)
pos.catalog.seed_sample_qsr_catalog()
pos.auth.register_user("boss1", "synth-pass", Role.SUPERVISOR)
token = pos.auth.authenticate("boss1", "synth-pass")
shift = pos.shifts.open_shift(token, "{DAY}", 0)
cart = Cart(); cart.add_item(pos.catalog.get_product("QSR-BGR-01"))
sale = pos.sales.complete_sale(token, shift, cart, [Tender("card", 12600)], "k")
refund = terminal.refund
def refund_then_die(*args):
    refund(*args)
    os.kill(os.getpid(), 9)
terminal.refund = refund_then_die
pos.returns.return_items(token, shift, sale.invoice_no, {{"QSR-BGR-01": 1}}, "x", "r")
"""
            result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
            self.assertIn(result.returncode, (-9, 9), result.stderr)  # Windows reports 9.
            terminal = SimulatedPaymentTerminal(state_path=Path(tmp) / "terminal.json")
            db = DatabaseManager(Path(tmp) / "pos.db")
            try:
                pos = build_services(db, self.config, SECRET, payment_terminal=terminal)
                self.assertEqual(pos.returns.finish_pending_returns(), (1, 0))
                self.assertEqual(pos.returns.finish_pending_returns(), (0, 0))
                self.assertEqual(terminal.refunded_total(), 12600)
            finally:
                db.close()


class TestCashManagement(SaleTestCase):
    def test_movements_and_counted_close(self) -> None:
        self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)])
        move = self.pos.cash.record
        move(self.cashier, self.shift, "float_in", 5000, "coins", "m1")
        move(self.cashier, self.shift, "paid_in", 1000, "refund from supplier", "m2")
        move(self.cashier, self.shift, "safe_drop", 8000, "drop", "m3", self.boss)
        move(self.cashier, self.shift, "safe_drop", 8000, "drop", "m3", self.boss)  # Same key: recorded once.
        move(self.cashier, self.shift, "paid_out", 600, "milk", "m4", self.boss)
        move(self.cashier, self.shift, "pickup", 2000, "bank", "m5", self.boss)
        for kind, amount, reason in (("safe_drop", 8001, "x"), ("bribe", 1, "x"), ("paid_in", 0, "x"), ("paid_in", 1, "")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                move(self.cashier, self.shift, kind, amount, reason, f"bad-{kind}-{amount}-{reason}", self.boss)
        for kind in ("safe_drop", "paid_out", "pickup"):
            for approval in (None, self.cashier):
                with self.subTest(kind=kind), self.assertRaises(SecurityError):
                    move(self.cashier, self.shift, kind, 1, "x", f"alone-{kind}", approval)
        self.assertEqual(
            self.rows("SELECT DISTINCT movement_type, approved_by FROM cash_movements ORDER BY rowid"),
            [("float_in", None), ("paid_in", None), ("safe_drop", "boss1"), ("paid_out", "boss1"), ("pickup", "boss1")],
        )
        report = self.pos.shifts.close_shift(self.cashier, counted_cash_paise=7900)
        self.assertEqual((report.expected_cash_paise, report.counted_cash_paise, report.variance_paise), (8000, 7900, -100))
        self.assertEqual(
            self.rows("SELECT closing_cash_paise, counted_cash_paise, variance_paise FROM shifts"), [(8000, 7900, -100)]
        )
        with self.assertRaises(ValueError):
            move(self.cashier, self.shift, "paid_in", 1, "late", "m6")


class TestInventory(SaleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.pos.inventory.adjust(self.boss, "BGR", 5, "delivery")
        self.pos.inventory.adjust(self.boss, "COLA", 10, "delivery")
        self.pos.inventory.set_threshold(self.boss, "BGR", 3)

    def on_hand(self) -> dict[str, int]:
        return {item.sku: item.on_hand for item in self.pos.inventory.list_stock()}

    def test_sale_with_combo_deducts_and_return_restores(self) -> None:
        sale = self.sell(self.cart(("BGR", 1, "CHEESE"), ("MEAL", 2)), [Tender("cash", 100000)])
        self.assertEqual(self.on_hand(), {"BGR": 2, "COLA": 8})
        self.assertEqual(sale.low_stock, ("BGR",))
        self.pos.returns.return_items(self.boss, self.shift, sale.invoice_no, {"MEAL": 1}, "x", "r1")
        self.assertEqual(self.on_hand(), {"BGR": 3, "COLA": 9})
        self.assertEqual(self.rows("SELECT sku, SUM(quantity) FROM stock_movements GROUP BY sku"), [("BGR", 3), ("COLA", 9)])

    def test_low_stock_does_not_block_sale(self) -> None:
        self.sell(self.cart(("BGR", 6)), [Tender("cash", 100000)])
        self.assertEqual(self.on_hand()["BGR"], -1)
        self.assertEqual([i.sku for i in self.pos.inventory.list_stock(low_only=True)], ["BGR"])

    def test_adjustment_needs_supervisor_and_reason(self) -> None:
        with self.assertRaises(SecurityError):
            self.pos.inventory.adjust(self.cashier, "BGR", 1, "x")
        for sku, change, reason in (("NOPE", 1, "x"), ("BGR", 0, "x"), ("BGR", 1, " "), ("MEAL", 1, "x")):
            with self.subTest(sku=sku), self.assertRaises(ValueError):
                self.pos.inventory.adjust(self.boss, sku, change, reason)

    def test_failed_sale_keeps_stock(self) -> None:
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=RuntimeError("full")):
            with self.assertRaises(RuntimeError):
                self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)])
        self.assertEqual(self.on_hand()["BGR"], 5)


if __name__ == "__main__":
    unittest.main()

"""Tests for modifiers, combos, discounts, catalog import, and split payment."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from meridian_pos.core import DatabaseManager, SecurityError
from meridian_pos.peripherals import FiscalManager, PeripheralError, PeripheralErrorCode, SimulatedPaymentTerminal
from meridian_pos.runtime import Discount, Tender, build_services

from .support import CONFIG_PATH, DAY, LEGACY_SQL, ROOT, SECRET, SaleTestCase

class TestPricing(SaleTestCase):
    def test_modifiers_change_price_and_make_separate_lines(self) -> None:
        cart = self.cart(("BGR", 1), ("BGR", 2, "CHEESE"), ("BGR", 1, "NOBUN", "CHEESE"))
        self.assertEqual(list(cart.items), ["BGR", "BGR+CHEESE", "BGR+CHEESE+NOBUN"])
        self.assertEqual([line.unit_price_paise for line in cart.priced_lines()], [12000, 14000, 13000])
        self.assertEqual(cart.subtotal_paise, 53000)
        with self.assertRaises(ValueError):
            self.cart(("COLA", 1, "CHEESE"))

    def test_combo_has_own_price_and_lists_components(self) -> None:
        receipt = self.sell(self.cart(("MEAL", 2)), [Tender("cash", 40000)])
        self.assertEqual(receipt.total_paise, 35700)
        self.assertIn("Burger", receipt.receipt_text)
        [(items,)] = self.rows("SELECT items_json FROM sales")
        self.assertEqual(
            json.loads(items)[0]["components"], [{"sku": "BGR", "quantity": 1}, {"sku": "COLA", "quantity": 1}]
        )

    def test_discounts_apply_before_gst(self) -> None:
        cart = self.cart(("BGR", 1), ("COLA", 1))
        cart.discount_line("BGR", Discount.percent(1000))
        cart.discount_order(Discount.fixed(1780))
        burger, cola = cart.priced_lines()
        # Burger 12000 - 1200 = 10800, order discount 1780 over 17800 is exactly 10%.
        self.assertEqual((burger.discount_paise, burger.subtotal_paise), (2280, 9720))
        self.assertEqual((cola.discount_paise, cola.subtotal_paise), (700, 6300))
        self.assertEqual((burger.cgst_paise, cola.cgst_paise), (243, 567))
        self.assertEqual(cart.discount_paise, 2980)

    def test_order_discount_never_loses_paise(self) -> None:
        for amount in (1, 2, 100, 9999, 30999, 31000, 99999):
            cart = self.cart(("BGR", 1), ("BGR", 1, "NOBUN"), ("COLA", 1))
            cart.discount_order(Discount.fixed(amount))
            lines = cart.priced_lines()
            self.assertEqual(sum(line.discount_paise for line in lines), min(amount, 30000))
            self.assertTrue(all(line.subtotal_paise >= 0 for line in lines))

    def test_invalid_discounts(self) -> None:
        for make in (lambda: Discount.fixed(0), lambda: Discount.percent(10001), lambda: Discount.percent(0)):
            with self.assertRaises(ValueError):
                make()
        with self.assertRaises(ValueError):
            self.cart(("BGR", 1)).discount_line("COLA", Discount.fixed(1))

    def test_discount_needs_supervisor(self) -> None:
        cart = self.cart(("BGR", 1))
        cart.discount_order(Discount.percent(5000))
        for approval in (None, self.cashier):
            with self.assertRaises(SecurityError):
                self.sell(cart, [Tender("cash", 20000)], approval=approval)
        receipt = self.sell(cart, [Tender("cash", 20000)], approval=self.boss)
        self.assertEqual(receipt.total_paise, 6300)
        self.assertEqual(self.rows("SELECT discount_paise, discount_approved_by FROM sales"), [(6000, "boss1")])

    def test_full_discount_sale_needs_no_tender(self) -> None:
        cart = self.cart(("BGR", 1))
        cart.discount_order(Discount.percent(10000))
        self.assertEqual(self.sell(cart, [], approval=self.boss).total_paise, 0)

    def test_catalog_import_is_all_or_nothing(self) -> None:
        good = {"sku": "NEW", "name": "New", "unit_price_paise": 100, "gst_rate_bps": 500}
        for bad in (
            {**good, "sku": "BAD+SKU"},
            {**good, "unit_price_paise": 10.5},
            {**good, "unit_price_paise": True},
            {**good, "gst_rate_bps": 10001},
            {**good, "components": [{"sku": "MISSING", "quantity": 1}]},
            {**good, "components": [{"sku": "MEAL", "quantity": 1}]},
            {"sku": "X"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.pos.catalog.import_catalog({"products": [good | {"sku": "GOOD"}, bad]})
        self.assertEqual([p.sku for p in self.pos.catalog.list_products()], ["BGR", "COLA", "MEAL"])


class TestSplitTender(SaleTestCase):
    def test_split_payment_gives_change_only_from_cash(self) -> None:
        cart = self.cart(("BGR", 1))  # 12600
        receipt = self.sell(cart, [Tender("card", 5000), Tender("upi", 3000), Tender("cash", 5000)])
        self.assertEqual((receipt.tendered_paise, receipt.change_paise), (13000, 400))
        self.assertEqual(
            self.rows("SELECT tender_type, amount_paise, status FROM sale_tenders ORDER BY tender_type"),
            [("card", 5000, "settled"), ("cash", 4600, "settled"), ("upi", 3000, "settled")],
        )
        self.assertEqual(self.pos.shifts.close_shift(self.cashier).expected_cash_paise, 4600)
        z_report = FiscalManager(self.db, self.pos.audit, self.config, Path(tempfile.mkdtemp())).end_of_day(DAY)
        for text in ("<CashCents>4600<", "<CardCents>5000<", "<UpiCents>3000<", "<GrossCents>12600<"):
            self.assertIn(text, z_report)

    def test_invalid_tenders_charge_nothing(self) -> None:
        cart = self.cart(("BGR", 1))
        for tenders in (
            [],
            [Tender("cash", 100)],
            [Tender("card", 12601)],
            [Tender("card", 12000), Tender("upi", 601)],
            [Tender("cheque", 12600)],
            [Tender("card", -1), Tender("cash", 13000)],
            [Tender("cash", 6000), Tender("cash", 7000)],
        ):
            with self.subTest(tenders=tenders), self.assertRaises(ValueError):
                self.sell(cart, tenders)
        self.assertEqual(self.terminal.open_references(), set())
        self.assertEqual(self.rows("SELECT * FROM sales"), [])

    def test_decline_voids_earlier_approvals_and_retry_works(self) -> None:
        cart = self.cart(("BGR", 1))
        self.terminal.declined_methods = {"upi"}
        with self.assertRaises(PeripheralError):
            self.sell(cart, [Tender("card", 6000), Tender("upi", 6600)])
        self.assertEqual(self.terminal.open_references(), set())
        self.assertEqual(self.rows("SELECT * FROM sales WHERE status = 'committed'"), [])
        self.sell(cart, [Tender("card", 12600)])
        self.assertEqual(len(self.terminal.open_references()), 1)

    def test_commit_failure_voids_payment(self) -> None:
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.sell(self.cart(("BGR", 1)), [Tender("card", 12600)])
        self.assertEqual(self.terminal.open_references(), set())

    def test_failed_void_is_kept_and_retried_by_recovery(self) -> None:
        cart = self.cart(("BGR", 1))
        offline = PeripheralError(PeripheralErrorCode.TIMEOUT, "offline")
        with mock.patch.object(self.terminal, "void", side_effect=offline):
            with self.assertRaises(RuntimeError):
                self.sell(cart, [Tender("card", 12600)], before_commit_hook=mock.Mock(side_effect=ValueError("x")))
            self.assertEqual(self.pos.sales.recover_incomplete_sales(), 0)
            with self.assertRaises(RuntimeError):  # Must not charge again while the first charge is open.
                self.sell(cart, [Tender("card", 12600)])
        self.assertEqual(self.rows("SELECT status FROM sale_tenders"), [("void_failed",)])
        self.assertEqual(self.pos.sales.recover_incomplete_sales(), 1)
        self.assertEqual(self.terminal.open_references(), set())

    def test_kill_after_card_approval_is_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = f"""
import os, sys
sys.path.insert(0, {str(ROOT)!r})
from pathlib import Path
from meridian_pos.core import DatabaseManager, Role, load_store_config
from meridian_pos.peripherals import SimulatedPaymentTerminal
from meridian_pos.runtime import Cart, Tender, build_services
db = DatabaseManager({tmp!r} + "/pos.db")
pos = build_services(db, load_store_config({str(CONFIG_PATH)!r}), {SECRET!r},
                     payment_terminal=SimulatedPaymentTerminal(state_path=Path({tmp!r}) / "terminal.json"))
pos.catalog.seed_sample_qsr_catalog()
pos.auth.register_user("cash1", "synth-pass", Role.CASHIER)
token = pos.auth.authenticate("cash1", "synth-pass")
cart = Cart(); cart.add_item(pos.catalog.get_product("QSR-BGR-01"))
pos.sales.complete_sale(token, pos.shifts.open_shift(token, "{DAY}", 0), cart, [Tender("card", 12600)], "k",
                        before_commit_hook=lambda: os.kill(os.getpid(), 9))
"""
            result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
            self.assertIn(result.returncode, (-9, 9), result.stderr)  # Windows reports 9.

            terminal = SimulatedPaymentTerminal(state_path=Path(tmp) / "terminal.json")
            self.assertEqual(len(terminal.open_references()), 1)
            db = DatabaseManager(Path(tmp) / "pos.db")
            try:
                pos = build_services(db, self.config, SECRET, payment_terminal=terminal)
                self.assertEqual(pos.sales.recover_incomplete_sales(), 1)
                self.assertEqual(terminal.open_references(), set())
                with db.transaction() as conn:
                    self.assertIsNone(conn.execute("SELECT 1 FROM sales").fetchone())
                    self.assertIsNone(conn.execute("SELECT 1 FROM invoice_sequences").fetchone())
            finally:
                db.close()

    def test_legacy_sales_become_cash_tenders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(Path(tmp) / "old.db")
            conn.executescript(LEGACY_SQL.read_text(encoding="utf-8"))
            conn.close()
            db = DatabaseManager(Path(tmp) / "old.db")
            with db.transaction() as conn:
                rows = [tuple(r) for r in conn.execute("SELECT tender_type, amount_paise, status FROM sale_tenders")]
            db.close()
        self.assertEqual(rows, [("cash", 33460, "settled")])

    def test_tax_inclusive_hsn_igst_and_round_off(self) -> None:
        from meridian_pos.runtime import Cart
        from meridian_pos.runtime.catalog import Product

        self.pos.catalog.import_catalog(
            {
                "products": [
                    {
                        "sku": "INC-TEA",
                        "name": "Masala Chai",
                        "unit_price_paise": 10500,
                        "gst_rate_bps": 500,
                        "hsn_code": "21069099",
                        "tax_inclusive": True,
                    },
                    {
                        "sku": "EXC-CAKE",
                        "name": "Plum Cake",
                        "unit_price_paise": 10025,
                        "gst_rate_bps": 500,
                        "hsn_code": "19059010",
                        "tax_inclusive": False,
                    },
                ]
            }
        )
        tea = self.pos.catalog.get_product("INC-TEA")
        self.assertEqual((tea.hsn_code, tea.tax_inclusive), ("21069099", True))

        # Tax-inclusive split GST: 105.00 @ 5% -> subtotal 100.00, CGST 2.50, SGST 2.50, total 105.00
        cart_inc = Cart()
        cart_inc.add_item(tea, 1)
        self.assertEqual((cart_inc.subtotal_paise, cart_inc.cgst_paise, cart_inc.sgst_paise, cart_inc.total_paise), (10000, 250, 250, 10500))

        # IGST + round_off: 100.25 @ 5% = 5.01 IGST -> raw 105.26 -> round_off -26 -> 105.00
        cart_igst = Cart(tax_system="igst", round_off=True)
        cart_igst.add_item(self.pos.catalog.get_product("EXC-CAKE"), 1)
        self.assertEqual((cart_igst.cgst_paise, cart_igst.sgst_paise, cart_igst.igst_paise), (0, 0, 501))
        self.assertEqual(cart_igst.round_off_paise, -26)
        self.assertEqual(cart_igst.total_paise, 10500)

        receipt = self.sell(cart_igst, [Tender("cash", 10500)], key="igst-round-1")
        self.assertIn("HSN: 19059010", receipt.receipt_text)
        self.assertIn("IGST:", receipt.receipt_text)
        self.assertIn("Round Off:", receipt.receipt_text)
        self.assertNotIn("CGST:", receipt.receipt_text)


if __name__ == "__main__":
    unittest.main()

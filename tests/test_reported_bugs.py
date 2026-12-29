"""Regression tests for discounts on tax-inclusive items, narrow receipts, password resets, and sale-demo."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from meridian_pos.cli import main
from meridian_pos.core import DatabaseManager, DBAuthManager, Role
from meridian_pos.core.security import SecurityError
from meridian_pos.peripherals.escpos import format_escpos_receipt
from meridian_pos.runtime.cart import Cart, Discount
from meridian_pos.runtime.catalog import Product
from meridian_pos.runtime.payments import Tender

from .support import CONFIG_PATH, SaleTestCase, close_log_files

PASSWORD = "synth-pass-1"


def product(sku: str, price: int, rate: int, inclusive: bool) -> Product:
    return Product(sku=sku, name=sku, unit_price_paise=price, gst_rate_bps=rate, tax_inclusive=inclusive)


class TestOrderDiscount(unittest.TestCase):
    def cart(self, discount: Discount, *products: Product) -> Cart:
        cart = Cart()
        for item in products:
            cart.add_item(item)
        cart.discount_order(discount)
        return cart

    def test_tax_inclusive_discount_applies_to_the_price_the_customer_sees(self) -> None:
        tea = product("TEA", 11800, 1800, True)
        cart = self.cart(Discount.percent(1000), tea)
        self.assertEqual((cart.discount_paise, cart.total_paise), (1180, 10620))
        self.assertEqual(self.cart(Discount.percent(10000), tea).total_paise, 0)
        self.assertEqual(self.cart(Discount.fixed(1800), tea).total_paise, 10000)
        self.assertEqual(self.cart(Discount.fixed(99999), tea).total_paise, 0)

    def test_exclusive_and_mixed_carts(self) -> None:
        tea, cake = product("TEA", 11800, 1800, True), product("CAKE", 10000, 500, False)
        self.assertEqual(self.cart(Discount.percent(1000), cake).total_paise, 9450)
        mixed = self.cart(Discount.percent(1000), tea, cake)
        self.assertEqual([line.discount_paise for line in mixed.priced_lines()], [1180, 1000])
        self.assertEqual(mixed.total_paise, 10620 + 9450)
        self.assertEqual(self.cart(Discount.percent(10000), tea, cake).total_paise, 0)


class TestNarrowReceipt(SaleTestCase):
    def lines(self, text: str, paper_mm: int) -> list[str]:
        raw = format_escpos_receipt(text, paper_mm=paper_mm, cut=False)
        return raw[2:].decode("ascii").rstrip("\n").split("\n")

    def test_every_amount_and_word_is_printed(self) -> None:
        receipt = self.sell(self.cart(("BGR", 12, "CHEESE"), ("COLA", 3)), [Tender("cash", 250000)])
        for paper_mm, width in ((58, 32), (80, 42)):
            lines = self.lines(receipt.receipt_text, paper_mm)
            self.assertLessEqual(max(map(len, lines)), width)
            printed = "".join("".join(lines).replace("=", "").replace("-", "").split())
            expected = "".join(receipt.receipt_text.replace("=", "").replace("-", "").split())
            self.assertEqual(printed, expected)
            total = next(line for line in lines if line.startswith("TOTAL:"))
            self.assertEqual(len(total), width)
            self.assertTrue(total.endswith(f"{receipt.total_paise // 100}.{receipt.total_paise % 100:02d}"))

    def test_a_long_label_keeps_its_amount_at_the_right(self) -> None:
        lines = self.lines(f"{'Subtotal (Excl. Tax):':<24} {'INR 123456.00':>17}", 58)
        self.assertEqual(lines, ["Subtotal (Excl. Tax):", "INR 123456.00".rjust(32)])
        self.assertEqual(self.lines("=" * 42, 58), ["=" * 32])


class TestPasswordReset(unittest.TestCase):
    def test_reset_ends_every_session(self) -> None:
        db = DatabaseManager(":memory:")
        self.addCleanup(db.close)
        auth = DBAuthManager(db, secret_key=b"k" * 32)
        auth.register_user("cash1", PASSWORD, Role.CASHIER)
        old = auth.authenticate("cash1", PASSWORD)
        self.assertTrue(auth.verify_token(old))
        auth.reset_password("cash1", "synth-pass-2")
        with self.assertRaises(SecurityError):
            auth.verify_token(old)
        self.assertTrue(auth.verify_token(auth.authenticate("cash1", "synth-pass-2")))


class TestSaleDemo(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(close_log_files)
        self.folder = Path(folder.name)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)

    def run_cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
            mock.patch("getpass.getpass", return_value=PASSWORD),
        ):
            code = main(["--config", str(CONFIG_PATH), *args])
        close_log_files()
        return code, out.getvalue()

    def test_demo_without_db_leaves_the_real_database_alone(self) -> None:
        self.assertEqual(self.run_cli("sale-demo")[0], 0)
        self.assertFalse((self.folder / "data" / "meridian_pos.db").exists())
        self.assertEqual(self.run_cli("user-add", "--username", "root1", "--role", "admin")[0], 0)

    def test_installed_launcher_with_the_store_database_leaves_it_alone(self) -> None:
        self.assertEqual(self.run_cli("--db", "store.db", "sale-demo")[0], 0)
        self.assertFalse(Path("store.db").exists())
        self.assertEqual(self.run_cli("--db", "store.db", "user-add", "--username", "root1", "--role", "admin")[0], 0)
        before = Path("store.db").read_bytes()
        self.assertEqual(self.run_cli("--db", "store.db", "sale-demo")[0], 0)
        self.assertEqual(Path("store.db").read_bytes(), before)
        self.assertEqual(self.run_cli("sale-demo", "--scratch-db", "store.db")[0], 1)

    def test_first_admin_can_be_added_after_a_demo_and_the_demo_login_is_off(self) -> None:
        self.assertEqual(self.run_cli("sale-demo", "--scratch-db", "pos.db")[0], 0)
        db = DatabaseManager("pos.db")
        users = DBAuthManager(db).list_users()
        db.close()
        self.assertEqual([(u["username"], u["active"]) for u in users], [("cashier1", False)])
        self.assertEqual(self.run_cli("--db", "pos.db", "user-add", "--username", "c2", "--role", "cashier")[0], 1)
        self.assertEqual(self.run_cli("--db", "pos.db", "user-add", "--username", "root1", "--role", "admin")[0], 0)
        self.assertEqual(self.run_cli("--db", "pos.db", "user-add", "--username", "root2", "--role", "admin")[0], 1)


if __name__ == "__main__":
    unittest.main()

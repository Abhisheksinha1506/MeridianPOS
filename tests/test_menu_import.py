"""Tests for the menu CSV check and the receipt header. All rates and names are synthetic."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from meridian_pos.cli import main
from meridian_pos.core import DatabaseManager, load_store_config
from meridian_pos.runtime import Cart, CatalogRepository, Tender, build_services
from meridian_pos.runtime.menu_import import COLUMNS, read_menu

from .support import CATALOG, CONFIG_PATH, ROOT, SECRET, SaleTestCase

TEMPLATE = ROOT / "config" / "menu_template.csv"
HEADER = ",".join(COLUMNS)
BURGER = "item,BGR,Burger,120.00,no,5,,,"
COLA = "item,COLA,Cola,70,no,18,,,yes"


class MenuTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def menu(self, *rows: str, header: str = HEADER, encoding: str = "utf-8") -> Path:
        path = self.dir / "menu.csv"
        path.write_text("\n".join([header, *rows]) + "\n", encoding=encoding)
        return path

    def errors(self, *rows: str, **kwargs) -> str:
        with self.assertRaises(ValueError) as caught:
            read_menu(self.menu(*rows, **kwargs))
        return str(caught.exception)


class TestReadMenu(MenuTestCase):
    def test_unedited_template_is_refused(self) -> None:
        with self.assertRaises(ValueError) as caught:
            read_menu(TEMPLATE)
        for row in (2, 5, 6):
            self.assertIn(f"row {row}: gst_percent", str(caught.exception))
            self.assertIn(f"row {row}: price_includes_gst", str(caught.exception))

    def test_prices_without_gst_give_the_same_catalog_as_json(self) -> None:
        menu = read_menu(self.menu(
            BURGER, "modifier,BGR,Extra cheese,20,,,CHEESE,,", "modifier,BGR,No bun,-10.00,,,NOBUN,,",
            COLA, "item,MEAL,Burger meal,170.00,no,5,,,", "combo_item,MEAL,,,,,BGR,1,", "combo_item,MEAL,,,,,COLA,1,",
        ))
        expected = [{"active": True, "modifiers": [], "components": [], **p} for p in CATALOG["products"]]
        self.assertEqual(menu.catalog, {"products": expected})
        self.assertEqual(menu.differences, [])

    def test_prices_with_gst_keep_the_single_item_price(self) -> None:
        menu = read_menu(self.menu("item,A,Wrap,99.00,yes,5,,,", "modifier,A,Dip,10.00,,,DIP,,", "modifier,A,Plain,-10.00,,,PLAIN,,"))
        db = DatabaseManager(":memory:")
        self.addCleanup(db.close)
        catalog = CatalogRepository(db)
        catalog.import_catalog(menu.catalog)
        product = catalog.get_product("A")
        for option, price in ((None, 9900), ("DIP", 10900), ("PLAIN", 8900)):
            cart = Cart()
            cart.add_item(product, 1, [product.modifier(option)] if option else [])
            self.assertEqual(cart.total_paise, price)

    def test_differences_of_prices_with_gst_are_listed(self) -> None:
        menu = read_menu(self.menu("item,A,Wrap,99.00,yes,5,,,", "item,B,Tea,105.00,yes,5,,,"))
        self.assertEqual(menu.differences, ["A: 2 x is 0.02 less, 3 x is 0.02 less, 10 x is 0.06 less"])

    def test_inactive_item_and_zero_rate(self) -> None:
        [product] = read_menu(self.menu("item,W,Water,20,no,0,,,no")).catalog["products"]
        self.assertEqual((product["active"], product["gst_rate_bps"]), (False, 0))

    def test_excel_file_with_byte_order_mark_and_empty_rows(self) -> None:
        path = self.menu(BURGER, ",,,,,,,,", "", encoding="utf-8-sig")
        self.assertEqual(len(read_menu(path).catalog["products"]), 1)

    def test_each_mistake_names_its_row(self) -> None:
        cases = {
            "gst_percent": ["item,A,A,10,no,,,,", "item,A,A,10,no,0.05,,,", "item,A,A,10,no,5%,,,", "item,A,A,10,no,101,,,"],
            "price_includes_gst": ["item,A,A,10,,5,,,", "item,A,A,10,maybe,5,,,"],
            "price_rupees": ["item,A,A,,no,5,,,", "item,A,A,10.005,no,5,,,", 'item,A,A,"1,200.00",no,5,,,', "item,A,A,-1,no,5,,,"],
            "active": ["item,A,A,10,no,5,,,perhaps"],
            "name": ["item,A,,10,no,5,,,"],
            "sku": ["item,A B,A,10,no,5,,,"],
            "type": ["product,A,A,10,no,5,,,"],
            "quantity must be empty": ["item,A,A,10,no,5,,2,"],
            "too many cells": ["item,A,A,10,no,5,,,yes,extra"],
        }
        for text, rows in cases.items():
            for row in rows:
                with self.subTest(row=row):
                    message = self.errors(row)
                    self.assertIn("row 2", message)
                    self.assertIn(text, message)

    def test_repeated_and_unknown_codes_are_refused(self) -> None:
        cheese = "modifier,BGR,Extra cheese,20,,,CHEESE,,"
        for rows, text in (
            ((BURGER, COLA, BURGER), "row 4: item BGR is already in row 2"),
            ((BURGER, cheese, cheese), "row 4: CHEESE is already in row 3"),
            ((cheese,), "row 2: there is no item BGR"),
            ((BURGER, "combo_item,BGR,,,,,FRIES,1,"), "row 3: there is no item FRIES"),
            ((BURGER, COLA, "combo_item,BGR,,,,,COLA,0,"), "row 4: quantity"),
        ):
            with self.subTest(text=text):
                self.assertIn(text, self.errors(*rows))

    def test_all_mistakes_are_listed_together(self) -> None:
        message = self.errors("item,A,A,,no,5,,,", "item,B,B,10,,5,,,")
        self.assertIn("row 2: price_rupees", message)
        self.assertIn("row 3: price_includes_gst", message)

    def test_wrong_columns_are_refused(self) -> None:
        self.assertIn("hsn", self.errors(BURGER + ",2106", header=HEADER + ",hsn"))
        self.assertIn("quantity", self.errors(header=HEADER.replace(",quantity", "")))
        self.assertIn("quantity", self.errors(header=HEADER + ",quantity"))
        self.assertIn("no items", self.errors())
        self.assertIn("UTF-8", self.errors("item,A,Café,10,no,5,,,", encoding="cp1252"))


class TestMenuCheckCommand(MenuTestCase):
    def run_check(self, path: Path, out: Path) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--db", str(self.dir / "never.db"), "menu-check", "--file", str(path), "--out", str(out)])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_writes_the_catalog_once_and_opens_no_database(self) -> None:
        out = self.dir / "catalog.json"
        path = self.menu("item,A,Wrap,99.00,yes,5,,,", BURGER)
        code, stdout, _ = self.run_check(path, out)
        self.assertEqual(code, 0)
        self.assertIn("A: 2 x is 0.02 less, 3 x is 0.02 less", stdout)
        self.assertRegex(stdout, r"BGR +Burger +120\.00 without +120\.00 +5% +126\.00")
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), read_menu(path).catalog)
        before = out.read_bytes()
        self.assertEqual(self.run_check(self.menu(COLA), out)[0], 1)
        self.assertEqual(out.read_bytes(), before)
        self.assertFalse((self.dir / "never.db").exists())

    def test_writes_nothing_after_a_mistake(self) -> None:
        out = self.dir / "catalog.json"
        code, _, stderr = self.run_check(TEMPLATE, out)
        self.assertEqual(code, 1)
        self.assertIn("row 2: gst_percent", stderr)
        self.assertFalse(out.exists())


class TestReceiptHeader(SaleTestCase):
    def documents(self) -> list[list[str]]:
        sale = self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)])
        note = self.pos.returns.void_sale(self.boss, self.shift, sale.invoice_no, "x", "v1")
        return [sale.receipt_text.split("\n"), note.receipt_text.split("\n")]

    def test_default_title_is_unchanged(self) -> None:
        invoice, note = self.documents()
        self.assertEqual(invoice[:2], ["=" * 42, "MERIDIAN QSR - TAX INVOICE".center(42)])
        self.assertEqual(note[:2], ["=" * 42, "MERIDIAN QSR - CREDIT NOTE (VOID)".center(42)])
        self.assertTrue(invoice[2].startswith("Store:") and note[2].startswith("Store:"))

    def test_header_replaces_the_default_name(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.ini"
        text = CONFIG_PATH.read_text(encoding="utf-8")
        long_line = "12 Example Road, Example Nagar, Example City 000000"
        path.write_text(text.replace("\nheader =", f"\nheader =\n    100% Veg Test Kitchen\n    {long_line}"), encoding="utf-8")
        header = load_store_config(path).receipt_header
        self.assertEqual(header, f"100% Veg Test Kitchen\n{long_line}")
        self.pos = build_services(self.db, replace(self.config, receipt_header=header), SECRET, payment_terminal=self.terminal)
        for document, title in zip(self.documents(), ("TAX INVOICE", "CREDIT NOTE (VOID)")):
            self.assertEqual(
                [line.strip() for line in document[1:5]],
                ["100% Veg Test Kitchen", "12 Example Road, Example Nagar, Example", "City 000000", title],
            )
            self.assertTrue(all(len(line) <= 42 for line in document))

    def test_header_lines_without_indent_are_refused(self) -> None:
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "store.ini"
        text = CONFIG_PATH.read_text(encoding="utf-8")
        for lines in ("Test Kitchen", "    Test Kitchen\nGSTIN: TEST"):
            with self.subTest(lines=lines):
                path.write_text(text.replace("\nheader =", f"\nheader =\n{lines}"), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_store_config(path)


if __name__ == "__main__":
    unittest.main()

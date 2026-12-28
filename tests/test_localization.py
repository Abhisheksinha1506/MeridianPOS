"""Tests for country localization, dynamic fields, tax systems, receipts, API, and CLI."""

from __future__ import annotations

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from meridian_pos import cli
from meridian_pos.core import DatabaseManager, Role, load_store_config
from meridian_pos.core.localization import (
    COUNTRY_PROFILES,
    LocalizationService,
    financial_year_for_date,
    format_money,
    get_country_profile,
    validate_country_fields,
)
from meridian_pos.peripherals import FiscalManager
from meridian_pos.runtime import Cart, Tender, build_services
from meridian_pos.runtime.waystation import WayStationServer
from tests.support import CATALOG, CONFIG_PATH, DAY, SECRET, SaleTestCase


class LocalizationUnitTests(unittest.TestCase):
    def test_profiles_and_field_validation(self) -> None:
        self.assertEqual(set(COUNTRY_PROFILES), {"IN", "US", "GB", "EU"})

        us = get_country_profile("us")
        self.assertEqual(us.currency_code, "USD")
        self.assertEqual(us.tax_system, "single")
        self.assertEqual(us.fy_start_month, 1)

        with self.assertRaises(ValueError):
            validate_country_fields(us, {})  # Missing required business_name
        with self.assertRaises(ValueError):
            validate_country_fields(us, {"business_name": "Acme", "state_code": "123"})
        with self.assertRaises(ValueError):
            validate_country_fields(us, {"business_name": "Acme", "unknown_field": "x"})

        cleaned = validate_country_fields(us, {"business_name": "Acme", "tax_id": "12-3456789", "state_code": "NY"})
        self.assertEqual(cleaned, {"business_name": "Acme", "tax_id": "12-3456789", "state_code": "NY"})

        in_profile = get_country_profile("IN")
        with self.assertRaises(ValueError):
            validate_country_fields(in_profile, {"business_name": "Shop", "tax_id": "BAD"})
        self.assertEqual(
            validate_country_fields(in_profile, {"business_name": "Shop", "tax_id": "29ABCDE1234F1Z5"})["tax_id"],
            "29ABCDE1234F1Z5",
        )

    def test_financial_year_and_money_formatting(self) -> None:
        self.assertEqual(financial_year_for_date("2026-12-27", fy_start_month=4), "FY26-27")
        self.assertEqual(financial_year_for_date("2026-03-31", fy_start_month=4), "FY25-26")
        self.assertEqual(financial_year_for_date("2026-12-27", fy_start_month=1), "FY2026")
        self.assertEqual(format_money(1250, "USD"), "USD 12.50")
        self.assertEqual(format_money(1250, "GBP"), "GBP 12.50")


class LocalizedSaleAndReturnTests(SaleTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Close the default shift opened by SaleTestCase.setUp so tests can switch countries cleanly.
        self.pos.shifts.close_shift(self.cashier, 0)

    def test_country_change_blocked_while_shift_open_or_eod_pending(self) -> None:
        shift = self.pos.shifts.open_shift(self.cashier, DAY, 0)
        with self.assertRaisesRegex(RuntimeError, "shift is open"):
            self.pos.localization.configure("US", {"business_name": "Blocked LLC"})
        # Updating fields for the active country is still allowed.
        updated = self.pos.localization.configure("IN", {"business_name": "Meridian Foods Pvt Ltd"})
        self.assertEqual(updated.profile.code, "IN")

        cart = self.cart(("BGR", 1))
        self.pos.sales.complete_sale(self.cashier, shift, cart, [Tender("cash", 12600)], "loc-block-1")
        self.pos.shifts.close_shift(self.cashier, 12600)
        with self.assertRaisesRegex(RuntimeError, "Z-report"):
            self.pos.localization.configure("US", {"business_name": "Blocked LLC"})

        with tempfile.TemporaryDirectory() as tmp:
            FiscalManager(self.db, self.pos.audit, self.config, Path(tmp)).end_of_day(DAY)
        switched = self.pos.localization.configure("US", {"business_name": "Allowed LLC"})
        self.assertEqual(switched.profile.code, "US")

    def test_us_sale_and_return_uses_usd_sales_tax_and_jan_fy(self) -> None:
        self.pos.localization.configure("US", {"business_name": "Meridian Burgers LLC", "tax_id": "12-3456789"})
        self.shift = self.pos.shifts.open_shift(self.cashier, DAY, 0)
        cart = Cart(tax_system="single")
        cart.add_item(self.pos.catalog.get_product("BGR"), 1)  # 12000 @ 5% = 600 tax, 12600 total
        self.assertEqual(cart.cgst_paise, 600)
        self.assertEqual(cart.sgst_paise, 0)
        self.assertEqual(cart.tax_paise, 600)

        with self.assertRaises(ValueError):
            self.sell(cart, [Tender("upi", 12600)], key="us-upi")

        receipt = self.sell(cart, [Tender("cash", 15000)], key="us-cash")
        self.assertTrue(receipt.invoice_no.startswith("FY2026/"))
        self.assertIn("Meridian Burgers LLC", receipt.receipt_text)
        self.assertIn("EIN / State Tax ID: 12-3456789", receipt.receipt_text)
        self.assertIn("USD 126.00", receipt.receipt_text)
        self.assertIn("Sales Tax:", receipt.receipt_text)
        self.assertNotIn("CGST:", receipt.receipt_text)

        note = self.pos.returns.return_items(
            self.cashier, self.shift, receipt.invoice_no, {"BGR": 1}, "wrong item", "ret-us-1", approval=self.boss
        )
        self.assertTrue(note.credit_note_no.startswith("CN2026/"))
        self.assertIn("USD 126.00", note.receipt_text)
        self.assertIn("Sales Tax:", note.receipt_text)

    def test_gb_sale_uses_gbp_vat_and_apr_fy(self) -> None:
        self.pos.localization.configure("GB", {"business_name": "Meridian Kitchen Ltd", "tax_id": "GB123456789"})
        self.shift = self.pos.shifts.open_shift(self.cashier, DAY, 0)
        cart = Cart(tax_system="single")
        cart.add_item(self.pos.catalog.get_product("BGR"), 1)
        receipt = self.sell(cart, [Tender("card", 12600)], key="gb-card")
        self.assertTrue(receipt.invoice_no.startswith("FY26-27/"))
        self.assertIn("GBP 126.00", receipt.receipt_text)
        self.assertIn("VAT:", receipt.receipt_text)
        self.assertIn("VAT Registration Number: GB123456789", receipt.receipt_text)


class LocalizationApiAndCliTests(unittest.TestCase):
    def test_waystation_localization_endpoints(self) -> None:
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as cleanup:
            tmp_path = Path(tmp)
            db = DatabaseManager(tmp_path / "pos.db")
            cleanup.callback(db.close)  # Before the folder goes: Windows cannot delete an open file.
            config = load_store_config(CONFIG_PATH)
            pos = build_services(db, config, SECRET)
            pos.catalog.import_catalog(CATALOG)
            pos.auth.register_user("admin1", "synth-admin", Role.ADMIN)
            pos.auth.register_user("cash1", "synth-cash", Role.CASHIER)
            server = WayStationServer(pos, FiscalManager(db, pos.audit, config, tmp_path / "fiscal"))
            server.start()
            cleanup.callback(server.stop)

            def call(path: str, body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                req = urllib.request.Request(f"http://127.0.0.1:{server.port}{path}", data=data, headers=headers)
                try:
                    with urllib.request.urlopen(req) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            _, admin_login = call("/api/login", {"username": "admin1", "password": "synth-admin"})
            _, cash_login = call("/api/login", {"username": "cash1", "password": "synth-cash"})

            code, loc = call("/api/localization", token=cash_login["token"])
            self.assertEqual(code, 200)
            self.assertEqual(loc["country"], "IN")
            self.assertIn("EU", loc["countries"])

            code, _ = call("/api/localization", {"country": "EU", "fields": {"business_name": "Bistro"}}, cash_login["token"])
            self.assertEqual(code, 403)

            code, updated = call(
                "/api/localization",
                {"country": "EU", "fields": {"business_name": "Meridian Bistro GmbH", "tax_id": "DE123456789"}},
                admin_login["token"],
            )
            self.assertEqual(code, 200)
            self.assertEqual(updated["localization"]["profile"]["currency_code"], "EUR")

            _, me = call("/api/me", token=cash_login["token"])
            self.assertEqual(me["localization"]["country"], "EU")

            code, priced = call("/api/cart/price", {"lines": [{"sku": "BGR", "quantity": 1}]}, cash_login["token"])
            self.assertEqual(code, 200)
            self.assertEqual(priced["lines"][0]["cgst_paise"], 600)
            self.assertEqual(priced["lines"][0]["sgst_paise"], 0)
            self.assertEqual(priced["tax_paise"], 600)

    def test_cli_store_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pos.db"
            with patch("builtins.print"):
                rc = cli.main(
                    [
                        "--config", str(CONFIG_PATH),
                        "--db", str(db_path),
                        "store-setup",
                        "--country", "US",
                        "--field", "business_name=Meridian Diner",
                        "--field", "state_code=CA",
                    ]
                )
            self.assertEqual(rc, 0)
            db = DatabaseManager(db_path)
            try:
                loc = LocalizationService(db).current()
                self.assertEqual(loc.country_code, "US")
                self.assertEqual(loc.fields, {"business_name": "Meridian Diner", "state_code": "CA"})
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()

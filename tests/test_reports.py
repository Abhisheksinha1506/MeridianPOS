"""Tests for X-reports, the extended Z-report, and the scanner simulator."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from meridian_pos.peripherals import FiscalManager, PeripheralError, SimulatedBarcodeScanner, z_report_as_dict
from meridian_pos.runtime import Tender, x_report

from .support import DAY, SaleTestCase


class TestReports(SaleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fiscal = FiscalManager(self.db, self.pos.audit, self.config, Path(tempfile.mkdtemp()))
        first = self.sell(self.cart(("BGR", 2), ("COLA", 1)), [Tender("card", 20000), Tender("cash", 20000)], "k1")
        second = self.sell(self.cart(("COLA", 1)), [Tender("upi", 8260)], "k2")
        self.pos.returns.return_items(self.boss, self.shift, first.invoice_no, {"BGR": 1}, "x", "r1")
        self.pos.returns.void_sale(self.boss, self.shift, second.invoice_no, "x", "v1")
        self.pos.cash.record(self.cashier, self.shift, "safe_drop", 1000, "drop", "m1", self.boss)

    def snapshot(self) -> list:
        return [self.rows(f"SELECT * FROM {t}") for t in ("shifts", "sales", "sale_returns", "fiscal_z_reports", "idc_queue")]

    def test_x_report_is_read_only_and_matches_close(self) -> None:
        before = self.snapshot()
        report = x_report(self.db, self.shift.shift_id)
        self.assertEqual(x_report(self.db, self.shift.shift_id), report)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(report["sales"], {"count": 2, "total_paise": 41720, "tax_paise": 3720, "discount_paise": 0, "round_off_paise": 0})
        self.assertEqual(report["returns"], {"return_count": 1, "void_count": 1, "total_paise": 20860, "tax_paise": 1860, "round_off_paise": 0})
        self.assertEqual(report["net"], {"total_paise": 20860, "tax_paise": 1860})
        self.assertEqual(report["cash_movements"], {"safe_drop": 1000})
        closed = self.pos.shifts.close_shift(self.cashier)
        self.assertEqual(report["expected_cash_paise"], closed.expected_cash_paise)
        with self.assertRaises(ValueError):
            x_report(self.db, "missing")

    def test_z_report_agrees_with_x_report_and_idc(self) -> None:
        x = x_report(self.db, self.shift.shift_id)
        self.pos.shifts.close_shift(self.cashier)
        z = z_report_as_dict(self.fiscal.end_of_day(DAY))
        self.assertEqual((z["ReceiptCount"], z["ReturnCount"], z["VoidCount"]), (2, 1, 1))
        self.assertEqual((z["GrossCents"], z["ReturnCents"], z["NetCents"]), (41720, 20860, 20860))
        self.assertEqual((z["TaxCents"], z["NetTaxCents"]), (3720, 1860))
        self.assertEqual((z["CashCents"], z["CardCents"], z["UpiCents"]), (13460, 20000, 8260))
        self.assertEqual(z["CumulativeNetCents"], 20860)
        self.assertEqual(
            z["Tenders"],
            [
                {"type": t, "sales_cents": v["sales_paise"], "refund_cents": v["refund_paise"], "net_cents": v["net_paise"]}
                for t, v in x["tenders"].items()
            ],
        )
        self.assertEqual(sum(b["base_cents"] + b["tax_cents"] for b in z["TaxBuckets"]), z["GrossCents"])
        self.assertEqual(sum(b["base_cents"] + b["tax_cents"] for b in z["ReturnTaxBuckets"]), z["ReturnCents"])

        batches = [json.loads(row[0]) for row in self.rows("SELECT payload_json FROM idc_queue ORDER BY rowid")]
        self.assertEqual([b["type"] for b in batches], ["sale", "sale", "return", "void", "shift", "z_report"])
        net = sum(b["total_paise"] for b in batches[:2]) - sum(b["total_paise"] for b in batches[2:4])
        self.assertEqual(net, z["NetCents"])
        self.assertEqual(batches[5]["report"], z)

    def test_changed_return_is_refused(self) -> None:
        self.pos.shifts.close_shift(self.cashier)
        with self.db.transaction() as conn:
            conn.execute("UPDATE sale_returns SET total_paise = total_paise + 1")
        with self.assertRaises(PeripheralError):
            self.fiscal.end_of_day(DAY)

    def test_simulated_scanner(self) -> None:
        scanner = SimulatedBarcodeScanner(["BGR", "COLA"])
        self.assertEqual([scanner.read_code(), scanner.read_code(), scanner.read_code()], ["BGR", "COLA", None])

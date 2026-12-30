"""Tests that register sales are the single source for Z-reports and IDC batches."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from unittest import mock

from meridian_pos.cli import main
from meridian_pos.core import AuditLogger, DBAuthManager, DatabaseManager, Role, SecurityError, load_store_config
from meridian_pos.peripherals import FiscalManager, PeripheralError
from meridian_pos.runtime import Cart, CatalogRepository, SaleService, ShiftManager
from meridian_pos.transfer import IDCTargetServer, IDCTransferClient

from .support import close_log_files

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
LEGACY_SQL = Path(__file__).resolve().parent / "fixtures" / "database_v1.sql"
DAY_1 = "2026-12-27"
DAY_2 = "2026-12-28"
BURGER = "QSR-BGR-01"  # 12000 paise, 5% GST -> 12600 total
COLA = "QSR-BEV-01"  # 7000 paise, 18% GST -> 8260 total


class UnifiedSalesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.cfg = load_store_config(CONFIG_PATH)
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)
        self.audit = AuditLogger(self.db)
        self.auth = DBAuthManager(self.db, secret_key=b"unified-test-secret")
        self.auth.register_user("cashier1", "synth-pass-1", Role.CASHIER)
        self.token = self.auth.authenticate("cashier1", "synth-pass-1")
        self.catalog = CatalogRepository(self.db)
        self.catalog.seed_sample_qsr_catalog()
        self.shifts, self.sales, self.fiscal = self.terminal_services(self.cfg)

    def terminal_services(self, cfg):
        return (
            ShiftManager(self.db, self.auth, self.audit, cfg),
            SaleService(self.db, self.auth, self.audit, cfg),
            FiscalManager(self.db, self.audit, cfg, self.tmp_path / "fiscal"),
        )

    def cart(self, **quantities: int) -> Cart:
        cart = Cart()
        for sku, quantity in ((BURGER, quantities.get("burgers", 0)), (COLA, quantities.get("colas", 0))):
            if quantity:
                cart.add_item(self.catalog.get_product(sku), quantity)
        return cart

    def sell(self, shift, key: str, cart: Cart | None = None, **kwargs):
        return self.sales.complete_cash_sale(
            self.token, shift, cart or self.cart(burgers=1), tendered_paise=100000, idempotency_key=key, **kwargs
        )

    def rows(self, sql: str) -> list[sqlite3.Row]:
        with self.db.transaction() as conn:
            return conn.execute(sql).fetchall()


class TestZReport(UnifiedSalesTestCase):
    def test_z_report_matches_shift_close_totals_and_gst_buckets(self) -> None:
        shift = self.shifts.open_shift(self.token, DAY_1, 0)
        self.sell(shift, "k1", self.cart(burgers=2, colas=1))
        self.sell(shift, "k2")
        report = self.shifts.close_shift(self.token)

        detail = ET.fromstring(self.fiscal.end_of_day(DAY_1)).find("ZDetail")
        self.assertEqual(detail.findtext("StoreId"), self.cfg.store_id)
        self.assertEqual(detail.findtext("TerminalId"), self.cfg.terminal_id)
        self.assertEqual(int(detail.findtext("ReceiptCount")), report.day_sale_count)
        self.assertEqual(int(detail.findtext("GrossCents")), report.day_total_paise)
        self.assertEqual(int(detail.findtext("CashCents")), report.day_total_paise)
        self.assertEqual(
            int(detail.findtext("TaxCents")), report.shift_cgst_paise + report.shift_sgst_paise
        )
        self.assertEqual(
            [b.attrib for b in detail.find("TaxBuckets")],
            [
                {"rate_bps": "500", "base_cents": "36000", "cgst_cents": "900", "sgst_cents": "900", "igst_cents": "0", "tax_cents": "1800"},
                {"rate_bps": "1800", "base_cents": "7000", "cgst_cents": "630", "sgst_cents": "630", "igst_cents": "0", "tax_cents": "1260"},
            ],
        )

    def test_repeated_end_of_day_returns_stored_report(self) -> None:
        for day, key in ((DAY_1, "k1"), (DAY_2, "k2")):
            self.sell(self.shifts.open_shift(self.token, day, 0), key)
            self.shifts.close_shift(self.token)
            first = self.fiscal.end_of_day(day)
            self.assertEqual(self.fiscal.end_of_day(day), first)

        rows = self.rows("SELECT cumulative_gross_cents, cumulative_tax_cents FROM fiscal_z_reports ORDER BY z_no")
        self.assertEqual([tuple(r) for r in rows], [(12600, 600), (25200, 1200)])

    def test_end_of_day_requires_closed_shift(self) -> None:
        with self.assertRaises(PeripheralError):
            self.fiscal.end_of_day(DAY_1)
        self.shifts.open_shift(self.token, DAY_1, 0)
        with self.assertRaises(PeripheralError):
            self.fiscal.end_of_day(DAY_1)
        self.assertEqual(self.rows("SELECT * FROM fiscal_z_reports"), [])

    def test_date_is_locked_after_z_report(self) -> None:
        self.shifts.open_shift(self.token, DAY_1, 0)
        self.shifts.close_shift(self.token)
        self.fiscal.end_of_day(DAY_1)
        for same_day in (DAY_1, "20261227"):
            with self.assertRaises(ValueError):
                self.shifts.open_shift(self.token, same_day, 0)
        self.assertEqual(self.shifts.open_shift(self.token, DAY_2, 0).business_date, DAY_2)

    def test_other_terminal_is_excluded(self) -> None:
        self.sell(self.shifts.open_shift(self.token, DAY_1, 0), "k1")
        self.shifts.close_shift(self.token)

        shifts2, sales2, fiscal2 = self.terminal_services(replace(self.cfg, device_number="02"))
        shift2 = shifts2.open_shift(self.token, DAY_1, 0)
        sales2.complete_cash_sale(self.token, shift2, self.cart(colas=1), 100000, "k2")
        shifts2.close_shift(self.token)

        self.assertIn("<GrossCents>12600</GrossCents>", self.fiscal.end_of_day(DAY_1))
        z2 = fiscal2.end_of_day(DAY_1)
        self.assertIn("<GrossCents>8260</GrossCents>", z2)
        self.assertIn("<CumulativeGrossCents>8260</CumulativeGrossCents>", z2)

    def test_mismatched_sale_items_are_refused(self) -> None:
        self.sell(self.shifts.open_shift(self.token, DAY_1, 0), "k1")
        self.shifts.close_shift(self.token)
        with self.db.transaction() as conn:
            conn.execute("UPDATE sales SET items_json = '[]'")
        with self.assertRaises(PeripheralError):
            self.fiscal.end_of_day(DAY_1)
        self.assertEqual(self.rows("SELECT * FROM fiscal_z_reports"), [])

    def test_database_with_duplicate_unknown_reports_still_opens(self) -> None:
        path = self.tmp_path / "legacy.db"
        insert = (
            "INSERT INTO fiscal_z_reports (store_id, terminal_id, business_date, receipt_count, void_count, gross_cents, "
            "tax_cents, cumulative_gross_cents, cumulative_tax_cents, xml_payload, created_at) "
            "VALUES ('00000', ?, '2026-12-27', 0, 0, 0, 0, 0, 0, '', '')"
        )
        legacy = sqlite3.connect(path)
        legacy.executescript(LEGACY_SQL.read_text(encoding="utf-8"))
        legacy.execute("DROP INDEX idx_z_reports_terminal_date")
        legacy.execute("DELETE FROM fiscal_z_reports")
        legacy.execute(insert, ("UNKNOWN",))
        legacy.execute(insert, ("UNKNOWN",))
        legacy.commit()
        legacy.close()

        reopened = DatabaseManager(path)
        try:
            with reopened.transaction() as conn:
                conn.execute(insert, (self.cfg.terminal_id,))
            with self.assertRaises(sqlite3.IntegrityError), reopened.transaction() as conn:
                conn.execute(insert, (self.cfg.terminal_id,))
        finally:
            reopened.close()


class TestSaleCommit(UnifiedSalesTestCase):
    def test_sale_on_closed_shift_is_rejected(self) -> None:
        stale_shift = self.shifts.open_shift(self.token, DAY_1, 0)
        self.shifts.close_shift(self.token)
        with self.assertRaises(ValueError):
            self.sell(stale_shift, "k1")
        self.assertEqual(self.rows("SELECT * FROM invoice_sequences"), [])
        self.assertEqual(self.rows("SELECT * FROM sales WHERE status = 'committed'"), [])

    def test_retry_with_changed_cart_stores_new_totals(self) -> None:
        shift = self.shifts.open_shift(self.token, DAY_1, 0)
        with self.assertRaises(RuntimeError):
            self.sell(shift, "k1", before_commit_hook=mock.Mock(side_effect=RuntimeError("crash")))
        receipt = self.sell(shift, "k1", self.cart(burgers=2, colas=1))

        [row] = self.rows("SELECT total_paise, items_json FROM sales")
        self.assertEqual(row["total_paise"], receipt.total_paise)
        self.assertEqual([i["qty"] for i in json.loads(row["items_json"])], [2, 1])
        self.assertEqual(self.shifts.close_shift(self.token).shift_total_paise, receipt.total_paise)

    def test_recovery_during_sale_fails_commit_cleanly(self) -> None:
        shift = self.shifts.open_shift(self.token, DAY_1, 0)
        with self.assertRaises(RuntimeError):
            self.sell(shift, "k1", before_commit_hook=self.sales.recover_incomplete_sales)
        for table in ("sales", "invoice_sequences", "idc_queue"):
            self.assertEqual(self.rows(f"SELECT * FROM {table}"), [], table)


class TestIDCFromSales(UnifiedSalesTestCase):
    def test_sale_and_replay_queue_one_batch(self) -> None:
        shift = self.shifts.open_shift(self.token, DAY_1, 0)
        receipt = self.sell(shift, "k1")
        self.sell(shift, "k1")

        [row] = self.rows("SELECT batch_id, terminal_id, status, payload_json FROM idc_queue")
        self.assertEqual((row["batch_id"], row["status"]), (receipt.sale_id, "pending"))
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["batch_id"], receipt.sale_id)
        self.assertEqual(payload["invoice_no"], receipt.invoice_no)
        self.assertEqual(payload["total_paise"], 12600)
        self.assertEqual(payload["tenders"], [{"type": "cash", "amount_paise": 12600}])
        self.assertEqual(payload["items"][0]["sku"], BURGER)
        self.assertNotIn("cashier1", row["payload_json"])

    def test_failed_enqueue_rolls_back_sale(self) -> None:
        shift = self.shifts.open_shift(self.token, DAY_1, 0)
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.sell(shift, "k1")
        self.assertEqual(self.rows("SELECT * FROM sales WHERE status = 'committed'"), [])
        self.assertEqual(self.rows("SELECT * FROM invoice_sequences"), [])

    def test_resend_after_lost_ack_is_stored_once(self) -> None:
        self.sell(self.shifts.open_shift(self.token, DAY_1, 0), "k1")
        server = IDCTargetServer()
        server.start()
        self.addCleanup(server.stop)
        client = IDCTransferClient(self.db, self.audit, "127.0.0.1", server.port)
        self.assertEqual(client.flush_pending(), (1, 0))
        with self.db.transaction() as conn:
            conn.execute("UPDATE idc_queue SET status = 'failed'")
        self.assertEqual(client.flush_pending(), (1, 0))
        self.assertEqual(len(server.received_batches), 1)

    def test_non_loopback_target_is_refused(self) -> None:
        with self.assertRaises(SecurityError):
            IDCTransferClient(self.db, self.audit, "192.0.2.10", 8888)


class TestCli(unittest.TestCase):
    def test_demo_sale_reaches_z_report_and_idc(self) -> None:
        server = IDCTargetServer()
        server.start()
        self.addCleanup(server.stop)
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            cfg_path = Path(tmp) / "store.ini"
            cfg_path.write_text(
                CONFIG_PATH.read_text(encoding="utf-8").replace(
                    "idc_target_port = 8888", f"idc_target_port = {server.port}"
                ),
                encoding="utf-8",
            )

            def run(*args: str) -> tuple[int, str]:
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = main(["--config", str(cfg_path), "--db", str(Path(tmp) / "pos.db"), *args])
                close_log_files()
                return code, out.getvalue()

            self.assertEqual(run("fiscal-eod", "--date", DAY_1)[0], 1)
            self.assertEqual(run("sale-demo", "--scratch-db", str(Path(tmp) / "pos.db"), "--date", DAY_1)[0], 0)
            code, z_report = run("fiscal-eod", "--date", DAY_1)
            self.assertEqual(code, 0)
            self.assertIn("<GrossCents>33460</GrossCents>", z_report)
            self.assertEqual(run("fiscal-eod", "--date", DAY_1), (0, z_report))
            self.assertEqual(run("idc-flush"), (0, "IDC flush: sent=3 failed=0\n"))
            self.assertEqual(run("idc-flush"), (0, "IDC flush: sent=0 failed=0\n"))
            self.assertEqual([b["type"] for b in server.received_batches], ["sale", "shift", "z_report"])


if __name__ == "__main__":
    unittest.main()

"""Phase 1 tests: login -> shift -> QSR cart -> India GST -> cash sale -> receipt -> shift close & crash recovery."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from meridian_pos.core import AuditLogger, DBAuthManager, DatabaseManager, Role, SecurityError, load_store_config
from meridian_pos.peripherals import SimulatedCashDrawer, SimulatedReceiptPrinter
from meridian_pos.peripherals import FiscalManager
from meridian_pos.runtime import (
    Cart,
    CatalogRepository,
    SaleService,
    ShiftManager,
    WayStationServer,
    build_services,
    financial_year_for_date,
)
from meridian_pos.transfer import IDCTargetServer


class TestPhase1Register(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_store_config(Path(__file__).resolve().parents[1] / "config" / "store_default.ini")

    def test_financial_year_rollover(self) -> None:
        self.assertEqual(financial_year_for_date("2026-12-27"), "FY26-27")
        self.assertEqual(financial_year_for_date("2027-03-31"), "FY26-27")
        self.assertEqual(financial_year_for_date("2027-04-01"), "FY27-28")

    def test_loopback_only_network_enforcement(self) -> None:
        db = DatabaseManager(":memory:")
        services = build_services(db, self.cfg, b"phase1-test-secret-key")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fiscal = FiscalManager(db, services.audit, self.cfg, Path(tmp))
            with self.assertRaises(SecurityError):
                WayStationServer(services, fiscal, host="0.0.0.0", port=0)
            with self.assertRaises(SecurityError):
                IDCTargetServer(host="192.0.2.11", port=0)
        finally:
            db.close()

    def test_full_sale_login_to_shift_close_and_restart_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pos.db"
            secret = b"phase1-test-secret-key"

            db = DatabaseManager(db_path)
            try:
                auth = DBAuthManager(db, secret_key=secret)
                audit = AuditLogger(db)
                auth.register_user("cashier1", "synth-pass-1", Role.CASHIER)
                token = auth.authenticate("cashier1", "synth-pass-1")

                catalog = CatalogRepository(db)
                catalog.seed_sample_qsr_catalog()

                shifts = ShiftManager(db, auth, audit, self.cfg)
                shift = shifts.open_shift(token, "2026-12-27", opening_float_paise=50000)
                with self.assertRaises(ValueError):
                    shifts.open_shift(token, "2026-12-27", opening_float_paise=10000)

                cart = Cart()
                # 2x Veg Burger @ 120.00 (5% GST = 2.5% CGST + 2.5% SGST) -> sub 24000, cgst 600, sgst 600
                # 1x Cola @ 70.00 (18% GST = 9% CGST + 9% SGST) -> sub 7000, cgst 630, sgst 630
                cart.add_item(catalog.get_product("QSR-BGR-01"), 2)
                cart.add_item(catalog.get_product("QSR-BEV-01"), 1)

                self.assertEqual(cart.subtotal_paise, 31000)
                self.assertEqual(cart.cgst_paise, 1230)
                self.assertEqual(cart.sgst_paise, 1230)
                self.assertEqual(cart.total_paise, 33460)

                drawer = SimulatedCashDrawer()
                printer = SimulatedReceiptPrinter()
                sales = SaleService(db, auth, audit, self.cfg, cash_drawer=drawer, printer=printer)

                receipt = sales.complete_cash_sale(
                    token, shift, cart, tendered_paise=35000, idempotency_key="sale-key-1"
                )
                self.assertEqual(receipt.invoice_no, "FY26-27/000001")
                self.assertEqual(receipt.change_paise, 1540)
                self.assertEqual(drawer.open_count, 1)
                self.assertEqual(len(printer.printed_receipts), 1)
                self.assertIn("CGST", receipt.receipt_text)
                self.assertIn("SGST", receipt.receipt_text)

                report = shifts.close_shift(token)
                self.assertEqual(report.committed_sale_count, 1)
                self.assertEqual(report.shift_total_paise, 33460)
                self.assertEqual(report.expected_cash_paise, 83460)
                self.assertEqual(report.day_total_paise, 33460)
            finally:
                db.close()

            # Simulate process restart on the same SQLite DB: invoice sequence must continue at 000002
            db2 = DatabaseManager(db_path)
            try:
                auth2 = DBAuthManager(db2, secret_key=secret)
                audit2 = AuditLogger(db2)
                token2 = auth2.authenticate("cashier1", "synth-pass-1")
                shifts2 = ShiftManager(db2, auth2, audit2, self.cfg)
                shift2 = shifts2.open_shift(token2, "2026-12-27", opening_float_paise=83460)

                cart2 = Cart()
                cart2.add_item(CatalogRepository(db2).get_product("QSR-FRY-01"), 1)  # 8000 + 200 + 200 = 8400
                sales2 = SaleService(db2, auth2, audit2, self.cfg)
                receipt2 = sales2.complete_cash_sale(
                    token2, shift2, cart2, tendered_paise=10000, idempotency_key="sale-key-2"
                )
                self.assertEqual(receipt2.invoice_no, "FY26-27/000002")

                report2 = shifts2.close_shift(token2)
                self.assertEqual(report2.day_sale_count, 2)
                self.assertEqual(report2.day_total_paise, 33460 + 8400)
            finally:
                db2.close()

    def test_crash_mid_payment_kill_and_restart_no_loss_or_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "crash_pos.db"
            cfg_path = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
            repo_root = Path(__file__).resolve().parents[1]

            # Child script runs login -> open shift -> begins cash sale -> prints READY_TO_KILL mid-payment
            child_script = tmp_path / "mid_payment_worker.py"
            child_script.write_text(
                f"""
import sys, time
sys.path.insert(0, {str(repo_root)!r})
from meridian_pos.core import AuditLogger, DBAuthManager, DatabaseManager, Role, load_store_config
from meridian_pos.runtime import Cart, CatalogRepository, SaleService, ShiftManager

cfg = load_store_config({str(cfg_path)!r})
db = DatabaseManager({str(db_path)!r})
auth = DBAuthManager(db, secret_key=b"crash-test-secret")
audit = AuditLogger(db)
auth.register_user("cashier1", "synth-pass-1", Role.CASHIER)
token = auth.authenticate("cashier1", "synth-pass-1")
catalog = CatalogRepository(db)
catalog.seed_sample_qsr_catalog()
shifts = ShiftManager(db, auth, audit, cfg)
shift = shifts.open_shift(token, "2026-12-27", opening_float_paise=50000)

cart = Cart()
cart.add_item(catalog.get_product("QSR-BGR-01"), 1)  # 12000 + 300 + 300 = 12600

def hang_mid_payment():
    print("READY_TO_KILL", flush=True)
    time.sleep(30)

sales = SaleService(db, auth, audit, cfg)
sales.complete_cash_sale(token, shift, cart, tendered_paise=20000, idempotency_key="crash-sale-1", before_commit_hook=hang_mid_payment)
""",
                encoding="utf-8",
            )

            proc = subprocess.Popen(
                [sys.executable, str(child_script)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert proc.stdout is not None and proc.stderr is not None
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "READY_TO_KILL")
            proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

            # Restart after SIGKILL: pending_payment must not appear as committed, and retry must commit cleanly once.
            db = DatabaseManager(db_path)
            try:
                auth = DBAuthManager(db, secret_key=b"crash-test-secret")
                audit = AuditLogger(db)
                token = auth.authenticate("cashier1", "synth-pass-1")
                shifts = ShiftManager(db, auth, audit, self.cfg)
                shift = shifts.get_open_shift()
                self.assertIsNotNone(shift)
                assert shift is not None

                sales = SaleService(db, auth, audit, self.cfg)
                removed = sales.recover_incomplete_sales()
                self.assertEqual(removed, 1)

                cart = Cart()
                cart.add_item(CatalogRepository(db).get_product("QSR-BGR-01"), 1)

                # Retry after crash -> commits once
                r1 = sales.complete_cash_sale(token, shift, cart, tendered_paise=20000, idempotency_key="crash-sale-1")
                self.assertEqual(r1.invoice_no, "FY26-27/000001")

                # Replay same idempotency_key (simulating post-commit crash) -> returns same receipt, no duplicate
                r2 = sales.complete_cash_sale(token, shift, cart, tendered_paise=20000, idempotency_key="crash-sale-1")
                self.assertEqual(r2.sale_id, r1.sale_id)
                self.assertEqual(r2.invoice_no, "FY26-27/000001")

                report = shifts.close_shift(token)
                self.assertEqual(report.committed_sale_count, 1)
                self.assertEqual(report.day_total_paise, 12600)
            finally:
                db.close()

    def test_secondary_till_partitions_invoice_and_credit_note_sequences(self) -> None:
        from dataclasses import replace
        from tests.support import CONFIG_PATH

        with tempfile.TemporaryDirectory() as tmp:
            db = DatabaseManager(Path(tmp) / "pos2.db")
            try:
                config = replace(load_store_config(CONFIG_PATH), device_number="02")
                self.assertEqual(config.terminal_id, "IN00101-POS02")
                pos = build_services(db, config, b"multi-till-secret-0123456789abcdef")
                pos.catalog.seed_sample_qsr_catalog()
                pos.auth.register_user("cash1", "synth-pass", Role.CASHIER)
                pos.auth.register_user("boss1", "synth-pass", Role.SUPERVISOR)
                cashier = pos.auth.authenticate("cash1", "synth-pass")
                boss = pos.auth.authenticate("boss1", "synth-pass")
                shift = pos.shifts.open_shift(cashier, "2026-12-27", 0)

                cart = Cart()
                cart.add_item(pos.catalog.get_product("QSR-BGR-01"), 1)
                receipt = pos.sales.complete_cash_sale(cashier, shift, cart, 20000, "till2-sale-1")
                self.assertEqual(receipt.invoice_no, "FY26-27/IN00101-POS02/000001")

                note = pos.returns.void_sale(cashier, shift, receipt.invoice_no, "mistake", "till2-void-1", approval=boss)
                self.assertEqual(note.credit_note_no, "CN26-27/IN00101-POS02/000001")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()

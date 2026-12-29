"""Tests for IGST, round-off, the schema upgrade, the audit chain, and the saved sync receiver."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from meridian_pos.cli import main
from meridian_pos.core import AuditLogger, DatabaseManager
from meridian_pos.core import database as database_module
from meridian_pos.peripherals.fiscal_manager import FiscalManager, z_report_as_dict
from meridian_pos.runtime import Cart, Tender
from meridian_pos.runtime.reports import x_report
from meridian_pos.transfer import IDCTargetServer, IDCTransferClient
from meridian_pos.transfer.client import enqueue_batch, prune_sent

from .support import CONFIG_PATH, DAY, LEGACY_SQL, SaleTestCase, close_log_files

IGST_ROUNDED = {"business_name": "Test Foods", "gst_supply": "igst", "round_off": "rupee"}


class StoreRulesTestCase(SaleTestCase):
    fields = IGST_ROUNDED

    def setUp(self) -> None:
        super().setUp()
        self.pos.shifts.close_shift(self.cashier)
        self.pos.localization.configure("IN", self.fields)
        self.shift = self.pos.shifts.open_shift(self.cashier, DAY, 0)
        self.pos.catalog.import_catalog(
            {
                "products": [
                    {"sku": "CAKE", "name": "Cake", "unit_price_paise": 3333, "gst_rate_bps": 500},
                    {"sku": "TEA", "name": "Tea", "unit_price_paise": 1049, "gst_rate_bps": 1800, "tax_inclusive": True},
                    {"sku": "GUM", "name": "Gum", "unit_price_paise": 20, "gst_rate_bps": 0},
                ]
            }
        )

    def store_cart(self, *lines: tuple[str, int]) -> Cart:
        cart = Cart.for_store(self.pos.localization.current())
        for sku, quantity in lines:
            cart.add_item(self.pos.catalog.get_product(sku), quantity)
        return cart

    def buy(self, *lines: tuple[str, int], key: str = "k1"):
        cart = self.store_cart(*lines)
        return self.sell(cart, [Tender("cash", cart.total_paise)], key)

    def give_back(self, invoice_no: str, quantities: dict[str, int], key: str):
        return self.pos.returns.return_items(self.cashier, self.shift, invoice_no, quantities, "x", key, self.boss)

    def end_day(self) -> dict:
        self.pos.shifts.close_shift(self.cashier)
        with tempfile.TemporaryDirectory() as folder:
            return z_report_as_dict(FiscalManager(self.db, self.pos.audit, self.config, Path(folder)).end_of_day(DAY))


class TestIgstAndRoundOff(StoreRulesTestCase):
    def test_sale_returns_and_reports_agree(self) -> None:
        sale = self.buy(("CAKE", 3), ("TEA", 1))
        self.assertEqual((sale.cgst_paise, sale.sgst_paise), (0, 0))
        self.assertGreater(sale.igst_paise, 0)
        self.assertEqual(sale.total_paise % 100, 0)
        self.assertEqual(sale.subtotal_paise + sale.igst_paise + sale.round_off_paise, sale.total_paise)

        notes = [self.give_back(sale.invoice_no, {"CAKE": 1}, f"r{n}") for n in range(3)]
        self.assertTrue(all(note.total_paise % 100 == 0 for note in notes))
        self.assertIn("IGST:", notes[0].receipt_text)
        x = x_report(self.db, self.shift.shift_id)
        self.assertEqual(x["sales"]["round_off_paise"], sale.round_off_paise)
        notes.append(self.give_back(sale.invoice_no, {"TEA": 1}, "r9"))
        self.assertEqual(sum(note.total_paise for note in notes), sale.total_paise)
        returned = self.rows("SELECT SUM(subtotal_paise), SUM(igst_paise), SUM(round_off_paise) FROM sale_returns")
        self.assertEqual(returned, [(sale.subtotal_paise, sale.igst_paise, sale.round_off_paise)])

        z = self.end_day()
        self.assertEqual((z["GrossCents"], z["NetCents"], z["NetTaxCents"]), (sale.total_paise, 0, 0))
        self.assertEqual((z["TaxCents"], z["RoundOffCents"]), (sale.igst_paise, sale.round_off_paise))
        self.assertEqual(sum(bucket["igst_cents"] for bucket in z["TaxBuckets"]), sale.igst_paise)
        batches = [json.loads(row[0]) for row in self.rows("SELECT payload_json FROM idc_queue ORDER BY rowid")]
        sold = next(batch for batch in batches if batch["type"] == "sale")
        self.assertEqual((sold["igst_paise"], sold["round_off_paise"]), (sale.igst_paise, sale.round_off_paise))

    def test_returns_never_exceed_the_rounded_payment(self) -> None:
        for count in range(1, 9):  # Exact totals of 0.20 to 1.60 round down and up.
            with self.subTest(count=count):
                cart = self.store_cart(("GUM", count))
                sale = self.sell(cart, [Tender("cash", cart.total_paise)], f"gum{count}")
                refunds = [
                    self.give_back(sale.invoice_no, {"GUM": 1}, f"gum{count}-{n}").total_paise for n in range(count)
                ]
                self.assertEqual(sum(refunds), sale.total_paise)
                self.assertGreaterEqual(min(refunds), 0)
        self.assertEqual(self.end_day()["NetCents"], 0)

    def test_void_of_a_rounded_sale(self) -> None:
        sale = self.buy(("CAKE", 1))
        note = self.pos.returns.void_sale(self.cashier, self.shift, sale.invoice_no, "x", "v1", self.boss)
        self.assertEqual(note.total_paise, sale.total_paise)
        self.assertEqual(self.end_day()["NetCents"], 0)

    def test_rules_cannot_change_during_a_business_day(self) -> None:
        plain = {"business_name": "Test Foods"}
        with self.assertRaisesRegex(RuntimeError, "shift is open"):
            self.pos.localization.configure("IN", plain)
        self.pos.localization.configure("IN", {**IGST_ROUNDED, "address": "New street"})  # Other fields may change.
        self.buy(("CAKE", 1))
        self.pos.shifts.close_shift(self.cashier)
        with self.assertRaisesRegex(RuntimeError, "End-of-Day"):
            self.pos.localization.configure("IN", plain)
        for bad in ({"gst_supply": "x"}, {"round_off": "yes"}, {"upi_id": "nobody"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.pos.localization.configure("IN", {**IGST_ROUNDED, **bad})


class TestUpgradeFromVersion7(unittest.TestCase):
    def test_old_sales_can_be_returned_and_reported(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pos.db"
            conn = sqlite3.connect(path)
            conn.executescript(LEGACY_SQL.read_text(encoding="utf-8"))
            conn.close()
            with mock.patch.object(database_module, "MIGRATIONS", database_module.MIGRATIONS[:7]):
                old = DatabaseManager(path)
                with old.transaction() as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 7)
                    conn.execute("INSERT INTO update_ledger VALUES ('P','1','installed','c','Installed p.pkg (v1)','t')")
                    before = conn.execute("SELECT invoice_no, total_paise FROM sales").fetchall()
                    before = [tuple(row) for row in before]
                old.close()
            db = DatabaseManager(path)
            with db.transaction() as conn:
                after = conn.execute(
                    "SELECT invoice_no, total_paise, igst_paise, round_off_paise, round_off_applied FROM sales"
                ).fetchall()
                self.assertEqual([tuple(row) for row in after], [(*row, 0, 0, 0) for row in before])
                ledger = conn.execute("SELECT status, reason FROM update_ledger WHERE package_id = 'P'").fetchone()
                self.assertEqual(tuple(ledger), ("staged", "Staged p.pkg (v1)"))
            audit = AuditLogger(db)
            self.assertEqual(audit.verify_chain(), (0, None))  # Old events have no hash.
            audit.record("t", "new", "x")
            self.assertEqual(audit.verify_chain(), (1, None))
            db.close()


class TestAuditChain(unittest.TestCase):
    def setUp(self) -> None:
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)
        self.audit = AuditLogger(self.db)
        for number in range(6):
            self.audit.record("t", "event", f"number={number}")

    def change(self, sql: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(sql)

    def test_changed_removed_and_unhashed_events_are_found(self) -> None:
        self.assertEqual(self.audit.verify_chain(), (6, None))
        for sql, wrong in (
            ("UPDATE audit_logs SET detail = 'other' WHERE id = 3", 3),
            ("DELETE FROM audit_logs WHERE id = 3", 4),
            ("DELETE FROM audit_logs WHERE id = 1", 2),
            ("UPDATE audit_logs SET entry_hash = NULL WHERE id = 3", 3),
            ("UPDATE audit_logs SET entry_hash = NULL WHERE id <= 3", 4),
        ):
            with self.subTest(sql=sql):
                self.setUp()
                self.change(sql)
                self.assertEqual(self.audit.verify_chain()[1], wrong)

    def test_pruning_keeps_the_chain(self) -> None:
        old = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
        self.change(f"UPDATE audit_logs SET created_at = '{old}' WHERE id <= 2 OR id = 5")
        self.assertEqual(self.audit.prune(180), 2)  # Event 5 stays, because event 3 is newer.
        self.assertEqual(self.audit.verify_chain()[1], 5)  # This test itself changed event 5.

        self.setUp()
        with mock.patch("meridian_pos.core.logging_audit.datetime") as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(days=400)
            self.assertEqual(self.audit.prune(180), 6)
        self.audit.record("t", "after", "x")
        self.assertEqual(self.audit.verify_chain(), (2, None))

    def test_two_connections_extend_one_chain(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            managers = [DatabaseManager(Path(folder) / "pos.db") for _ in range(2)]

            def write(audit: AuditLogger) -> None:
                for number in range(20):
                    audit.record("t", "event", str(number))

            threads = [threading.Thread(target=write, args=(AuditLogger(db),)) for db in managers]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(AuditLogger(managers[0]).verify_chain(), (40, None))
            for db in managers:
                db.close()


class TestSavedReceiver(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(close_log_files)
        self.folder = Path(folder.name)
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)

    def queue(self, *batch_ids: str) -> None:
        with self.db.transaction() as conn:
            for batch_id in batch_ids:
                enqueue_batch(conn, "IN00101-POS01", batch_id, {"terminal_id": "IN00101-POS01"})

    def statuses(self) -> list[tuple]:
        with self.db.transaction() as conn:
            return [tuple(row) for row in conn.execute("SELECT batch_id, status FROM idc_queue ORDER BY rowid")]

    def test_batches_survive_a_restart_and_a_storage_error_is_retried(self) -> None:
        store = DatabaseManager(self.folder / "office.db")
        server = IDCTargetServer(db=store)
        server.start()
        client = IDCTransferClient(self.db, AuditLogger(self.db), "127.0.0.1", server.port)
        self.queue("a", "b")
        with mock.patch.object(server._server, "save_batch", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(client.flush_pending(), (0, 1))
        self.assertEqual(self.statuses(), [("a", "failed"), ("b", "pending")])
        self.assertEqual(client.flush_pending(), (2, 0))
        with self.db.transaction() as conn:
            conn.execute("UPDATE idc_queue SET status = 'pending' WHERE batch_id = 'a'")  # As after a lost ACK.
        self.assertEqual(client.flush_pending(), (1, 0))
        server.stop()
        store.close()
        store = DatabaseManager(self.folder / "office.db")
        self.addCleanup(store.close)
        again = IDCTargetServer(db=store)
        self.addCleanup(again._server.server_close)
        self.assertEqual([batch["batch_id"] for batch in again.received_batches], ["a", "b"])

    def test_only_old_delivered_batches_are_pruned(self) -> None:
        self.queue("old", "new", "waiting", "refused")
        old, now = "2020-01-01T00:00:00+00:00", datetime.now(timezone.utc).isoformat()
        with self.db.transaction() as conn:
            conn.execute("UPDATE idc_queue SET created_at = ?", (old,))
            conn.execute("UPDATE idc_queue SET status = 'sent', sent_at = ? WHERE batch_id = 'old'", (old,))
            conn.execute("UPDATE idc_queue SET status = 'sent', sent_at = ? WHERE batch_id = 'new'", (now,))
            conn.execute("UPDATE idc_queue SET status = 'rejected' WHERE batch_id = 'refused'")
        self.assertEqual(prune_sent(self.db, 180), 1)
        self.assertEqual([row[0] for row in self.statuses()], ["new", "waiting", "refused"])

    def test_receiver_and_audit_commands(self) -> None:
        def run(*args: str) -> tuple[int, str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = main(["--config", str(CONFIG_PATH), "--db", str(self.folder / "pos.db"), *args])
            return code, out.getvalue()

        self.assertIn("Refusing non-loopback", run("idc-receive", "--host", "0.0.0.0", "--port", "0")[1])
        self.assertIn("expected TERMINAL=FILE", run("idc-receive", "--key", "x")[1])
        with mock.patch("signal.signal") as install:
            stopped = mock.Mock(wait=lambda: None)
            with mock.patch("meridian_pos.cli._stop_on_signal", return_value=stopped):
                code, out = run("idc-receive", "--port", "0")
            install.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn("Receiving batches on 127.0.0.1:", out)
        self.assertEqual(run("audit-verify")[0], 0)
        db = DatabaseManager(self.folder / "pos.db")
        audit = AuditLogger(db)
        audit.record("t", "event", "x")
        with db.transaction() as conn:
            conn.execute("UPDATE audit_logs SET detail = 'y'")
        db.close()
        code, out = run("audit-verify")
        self.assertEqual(code, 1)
        self.assertIn("was changed", out)


if __name__ == "__main__":
    unittest.main()

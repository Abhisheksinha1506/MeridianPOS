"""Integration tests for BootSync, register sales, FiscalManager, PaymentDriver, IDCTransfer, and WayStation."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from meridian_pos.core import AuditLogger, DBAuthManager, DatabaseManager, Role, load_store_config
from meridian_pos.peripherals import FiscalManager, PaymentRequest, PaymentTransactionType, SimulatedPaymentTerminal
from meridian_pos.runtime import BootSynchronizer, Cart, CatalogRepository, SaleService, ShiftManager, WayStationServer, build_services, sign_store_share
from meridian_pos.transfer import IDCTargetServer, IDCTransferClient


class TestRuntimeFiscalAndTransfer(unittest.TestCase):
    def test_end_to_end_register_fiscal_and_idc_transfer(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
        cfg = load_store_config(cfg_path)
        db = DatabaseManager(":memory:")
        idc_server = IDCTargetServer(host="127.0.0.1", port=0)
        idc_server.start()
        try:
            audit = AuditLogger(db)
            auth = DBAuthManager(db)
            auth.register_user("cashier1", "synth-pass-1", Role.CASHIER)
            token = auth.authenticate("cashier1", "synth-pass-1")
            catalog = CatalogRepository(db)
            catalog.seed_sample_qsr_catalog()
            with tempfile.TemporaryDirectory() as tmp:
                idc_client = IDCTransferClient(db, audit, "127.0.0.1", idc_server.port)
                shifts = ShiftManager(db, auth, audit, cfg)
                fiscal = FiscalManager(db, audit, cfg, Path(tmp) / "fiscal")

                fiscal.start_of_day("2026-12-27")
                shift = shifts.open_shift(token, "2026-12-27", opening_float_paise=0)
                cart = Cart()
                cart.add_item(catalog.get_product("QSR-BGR-01"), 2)
                receipt = SaleService(db, auth, audit, cfg).complete_cash_sale(
                    token, shift, cart, tendered_paise=30000, idempotency_key="sale-1"
                )
                shifts.close_shift(token)

                self.assertEqual(idc_client.flush_pending(), (2, 0))
                self.assertEqual(len(idc_server.received_batches), 2)
                self.assertEqual(idc_server.received_batches[0]["invoice_no"], receipt.invoice_no)

                z_xml = fiscal.end_of_day("2026-12-27")
                self.assertIn("<ReceiptCount>1</ReceiptCount>", z_xml)
                self.assertIn("<GrossCents>25200</GrossCents>", z_xml)
                self.assertTrue(fiscal.run_firmware_update(b"FCU-FW-1.0"))
        finally:
            idc_server.stop()
            db.close()

    def test_payment_simulator_and_slip(self) -> None:
        term = SimulatedPaymentTerminal(acquirer_id=62, slip_width=42)
        resp = term.process(PaymentRequest(reference_id="ORD-1", tx_type=PaymentTransactionType.SALE, amount_cents=4500))
        self.assertTrue(resp.approved)
        self.assertIn("APPROVAL:", resp.slip_text)
        term.process(PaymentRequest(reference_id="ORD-1", tx_type=PaymentTransactionType.VOID, amount_cents=4500))

    def test_boot_sync_and_waystation_http(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
        cfg = load_store_config(cfg_path)
        db = DatabaseManager(":memory:")
        audit = AuditLogger(db)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bo_root = tmp_path / "bo_share"
            (bo_root / "STORE_CONFIG" / "Global_Config").mkdir(parents=True)
            (bo_root / "STORE_CONFIG" / "Global_Config" / "catalog.xml").write_text("<Catalog/>", encoding="utf-8")
            (bo_root / "STORE_CONFIG" / "POS01").mkdir(parents=True)
            (bo_root / "STORE_CONFIG" / "POS01" / "terminal.ini").write_text("[pos]\nid=1\n", encoding="utf-8")
            diag_file = tmp_path / "sysinfo.txt"
            diag_file.write_text("OK", encoding="utf-8")

            key = b"synthetic-manifest-key-0123456789ab"
            sign_store_share(bo_root, 1, key)
            sync = BootSynchronizer(cfg, audit, db, key)
            res = sync.run(bo_root, tmp_path / "local_runtime", [diag_file])
            self.assertEqual(res.diagnostics_uploaded, 1)
            self.assertEqual(res.configs_synced, 2)

        services = build_services(db, cfg, b"synthetic-session-key-0123456789ab")
        services.auth.register_user("tech1", "synth-pass", Role.TECHNICIAN)
        fiscal_dir = tempfile.TemporaryDirectory()
        self.addCleanup(fiscal_dir.cleanup)
        ws = WayStationServer(services, FiscalManager(db, audit, cfg, Path(fiscal_dir.name)), port=0)
        ws.start()
        try:
            base = f"http://127.0.0.1:{ws.port}"
            with urllib.request.urlopen(f"{base}/health") as r:
                health = json.loads(r.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            login = urllib.request.Request(
                f"{base}/api/login", data=json.dumps({"username": "tech1", "password": "synth-pass"}).encode("utf-8")
            )
            with urllib.request.urlopen(login) as r:
                token = json.loads(r.read())["token"]

            req = urllib.request.Request(
                f"{base}/api/workflows/execute",
                data=json.dumps({"workflow": "GetNodeStatusList"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                wf = json.loads(r.read().decode("utf-8"))
                self.assertEqual(len(wf["nodes"]), 1)
                self.assertEqual(wf["nodes"][0]["terminal_id"], "IN00101-POS01")
        finally:
            ws.stop()
            db.close()


if __name__ == "__main__":
    unittest.main()

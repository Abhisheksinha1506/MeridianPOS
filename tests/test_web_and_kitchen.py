"""Tests for WayStation security, workflows, kitchen routing, and the web register API."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from meridian_pos.core import Role, SecurityError, client_tls_context, server_tls_context
from meridian_pos.peripherals import FiscalManager
from meridian_pos.runtime import Tender, WayStationServer

from .support import DAY, SaleTestCase, create_certificate

SCRIPT = "<script>alert(1)</script>"


class WebTestCase(SaleTestCase):
    tls_client: ssl.SSLContext | None = None

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.pos.auth.register_user("tech1", "synth-pass", Role.TECHNICIAN)
        self.start()
        self.cash_token = self.login("cash1")
        self.boss_token = self.login("boss1")

    def start(self, **kwargs) -> None:
        fiscal = FiscalManager(self.db, self.pos.audit, self.config, self.tmp / "fiscal")
        self.web = WayStationServer(self.pos, fiscal, port=0, **kwargs)
        self.web.start()
        self.addCleanup(self.web.stop)

    def request(self, method: str, path: str, body=None, token: str | None = None, raw: bytes | None = None):
        if self.tls_client:
            conn = http.client.HTTPSConnection("127.0.0.1", self.web.port, timeout=10, context=self.tls_client)
        else:
            conn = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=10)
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            self.headers = response.headers
            text = response.read().decode()
            is_json = response.headers.get("Content-Type", "").startswith("application/json")
            return response.status, json.loads(text) if is_json else text
        finally:
            conn.close()

    def login(self, username: str) -> str:
        status, body = self.request("POST", "/api/login", {"username": username, "password": "synth-pass"})
        self.assertEqual(status, 200, body)
        return body["token"]

    def sale(self, key: str = "w1", token: str | None = None, **extra):
        body = {
            "lines": [{"sku": "BGR", "quantity": 1, "modifiers": ["CHEESE"]}],
            "tenders": [{"type": "cash", "amount_paise": 20000}],
            "idempotency_key": key,
            **extra,
        }
        return self.request("POST", "/api/sales", body, token or self.cash_token)


class TestAccessControl(WebTestCase):
    def test_every_api_route_needs_a_token(self) -> None:
        for method, path in self.web.api_routes():
            if path == "/api/login":
                continue
            for token in (None, "garbage", self.cash_token[:-4] + "AAAA"):
                with self.subTest(path=path, token=token):
                    self.assertEqual(self.request(method, path, {} if method == "POST" else None, token)[0], 401)

    def test_wrong_role_is_403(self) -> None:
        for method, path, body in (
            ("GET", "/api/reports/x", None),
            ("GET", f"/api/reports/z?date={DAY}", None),
            ("POST", "/api/stock/adjust", {"sku": "BGR", "change": 1, "reason": "x"}),
            ("POST", "/api/workflows/execute", {"workflow": "CloseBusinessDay"}),
            ("POST", "/api/workflows/execute", {"workflow": "OpenBusinessDay"}),
            ("POST", "/api/workflows/execute", {"workflow": "FilterAuditLogs"}),
            ("POST", "/api/nodes/heartbeat", {}),
        ):
            with self.subTest(path=path, body=body):
                self.assertEqual(self.request(method, path, body, self.cash_token)[0], 403)
        self.assertEqual(self.sale(token=self.login("tech1"))[0], 403)

    def test_disabled_user_loses_access(self) -> None:
        self.pos.auth.deactivate_user("cash1")
        self.assertEqual(self.request("GET", "/api/me", token=self.cash_token)[0], 401)

    def test_login_is_throttled(self) -> None:
        def attempt(username: str, password: str) -> int:
            return self.request("POST", "/api/login", {"username": username, "password": password})[0]

        with ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(lambda _: attempt("cash1", "wrong"), range(8)))
        self.assertEqual((codes.count(401), codes.count(429)), (5, 3))
        self.assertEqual(attempt("cash1", "synth-pass"), 429)
        self.assertEqual(attempt("boss1", "synth-pass"), 200)

    def test_approver_passwords_are_throttled_too(self) -> None:
        def attempt(password: str) -> tuple[int, dict]:
            return self.sale(
                discount={"percent_bps": 1000}, approver={"username": "boss1", "password": password}
            )

        self.assertEqual([attempt("wrong")[0] for _ in range(6)], [403] * 5 + [429])
        self.assertEqual(attempt("synth-pass")[0], 429)

    def test_bad_requests(self) -> None:
        for raw in (b"{", b"[]", b"\xff", b""):
            with self.subTest(raw=raw):
                self.assertEqual(self.request("POST", "/api/sales", token=self.cash_token, raw=raw)[0], 400)
        for body in (
            {"lines": [{"sku": "BGR", "quantity": True}]},
            {"lines": [{"sku": "BGR", "quantity": 1.5}]},
            {"lines": "x"},
            {"lines": [{"sku": "NOPE", "quantity": 1}]},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", "/api/cart/price", body, self.cash_token)[0], 400)
        self.assertEqual(self.request("GET", "/api/none", token=self.cash_token)[0], 404)
        self.assertEqual(self.request("GET", "/../pyproject.toml")[0], 404)
        self.assertEqual(self.request("GET", "/api/sales?invoice=x", token=self.cash_token)[0], 400)
        with socket.create_connection(("127.0.0.1", self.web.port), timeout=5) as sock:
            sock.sendall(b"POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999\r\n\r\n")
            self.assertIn(b" 413 ", sock.recv(200))

    def test_internal_error_hides_details(self) -> None:
        with mock.patch.object(self.pos.catalog, "list_products", side_effect=KeyError("secret detail")):
            status, body = self.request("GET", "/api/catalog", token=self.cash_token)
        self.assertEqual(status, 500)
        self.assertNotIn("secret", json.dumps(body))


class TestTls(WebTestCase):
    def start(self, **kwargs) -> None:
        certificate, private_key = create_certificate(self.tmp)
        with self.assertRaisesRegex(FileNotFoundError, "absent.crt"):  # The operator must see which file.
            server_tls_context(self.tmp / "absent.crt", private_key)
        self.tls_client = client_tls_context(certificate)
        super().start(tls=server_tls_context(certificate, private_key))

    def test_https_works_and_silent_client_does_not_block(self) -> None:
        with socket.create_connection(("127.0.0.1", self.web.port), timeout=5):
            self.assertEqual(self.request("GET", "/health")[0], 200)
        self.assertEqual(self.sale()[0], 200)

    def test_non_loopback_needs_tls(self) -> None:
        fiscal = FiscalManager(self.db, self.pos.audit, self.config, self.tmp / "fiscal")
        with self.assertRaises(SecurityError):
            WayStationServer(self.pos, fiscal, host="0.0.0.0")


class TestRegisterApi(WebTestCase):
    def test_full_day(self) -> None:
        status, priced = self.request(
            "POST", "/api/cart/price", {"lines": [{"sku": "BGR", "quantity": 1, "modifiers": ["CHEESE"]}]}, self.cash_token
        )
        self.assertEqual((status, priced["total_paise"]), (200, 14700))
        self.assertEqual(self.sale(expected_total_paise=14699)[0], 409)
        status, sale = self.sale(expected_total_paise=14700)
        self.assertEqual((status, sale["total_paise"], sale["change_paise"]), (200, 14700, 5300))
        self.assertEqual(self.sale()[1]["invoice_no"], sale["invoice_no"])  # Same key.

        self.assertEqual(self.sale("w2", discount={"percent_bps": 1000})[0], 403)
        approver = {"username": "boss1", "password": "synth-pass"}
        self.assertEqual(self.sale("w2", discount={"percent_bps": 1000}, approver=approver)[0], 200)

        status, found = self.request("GET", f"/api/sales?invoice={sale['invoice_no']}", token=self.cash_token)
        self.assertEqual((status, found["lines"][0]["returnable"]), (200, 1))
        refund = {
            "invoice_no": sale["invoice_no"], "quantities": {"BGR+CHEESE": 1}, "reason": SCRIPT,
            "idempotency_key": "r1", "approver": approver,
        }
        status, note = self.request("POST", "/api/returns", refund, self.cash_token)
        self.assertEqual((status, note["total_paise"]), (200, 14700))
        self.assertEqual(self.request("POST", "/api/returns", {**refund, "idempotency_key": "r2"}, self.cash_token)[0], 400)

        movement = {"type": "paid_out", "amount_paise": 230, "reason": "milk", "idempotency_key": "m1"}
        self.assertEqual(self.request("POST", "/api/cash", movement, self.cash_token)[0], 403)
        self.assertEqual(self.request("POST", "/api/cash", {**movement, "approver": approver}, self.cash_token)[0], 200)
        status, x = self.request("GET", "/api/reports/x", token=self.boss_token)
        self.assertEqual((status, x["net"]["total_paise"], x["expected_cash_paise"]), (200, 13230, 13000))
        self.assertNotIn("expected", json.dumps(self.request("GET", "/api/shift", token=self.cash_token)[1]))

        workflow = {"workflow": "CloseBusinessDay", "params": {"business_date": DAY}}
        self.assertEqual(self.request("POST", "/api/workflows/execute", workflow, self.boss_token)[0], 409)
        self.assertEqual(self.request("POST", "/api/shift/close", {}, self.cash_token)[0], 400)
        status, closed = self.request("POST", "/api/shift/close", {"counted_cash_paise": 13000}, self.cash_token)
        self.assertEqual((status, closed["variance_paise"]), (200, 0))
        status, result = self.request("POST", "/api/workflows/execute", workflow, self.boss_token)
        self.assertEqual((status, result["report"]["NetCents"]), (200, 13230))
        self.assertEqual(self.request("GET", f"/api/reports/z?date={DAY}", token=self.boss_token)[1], result["report"])
        reopen = {"workflow": "OpenBusinessDay", "params": {"business_date": DAY}}
        self.assertEqual(self.request("POST", "/api/workflows/execute", reopen, self.boss_token)[0], 400)

    def test_found_sale_tells_lines_with_different_modifiers_apart(self) -> None:
        receipt = self.sell(self.cart(("BGR", 1), ("BGR", 1, "CHEESE", "NOBUN")), [Tender("cash", 30000)])
        _, found = self.request("GET", f"/api/sales?invoice={receipt.invoice_no}", token=self.cash_token)
        self.assertEqual([line["modifiers"] for line in found["lines"]], [[], ["Extra cheese", "No bun"]])

    def test_parallel_requests_with_one_key_make_one_sale(self) -> None:
        tenders = [{"type": "card", "amount_paise": 14700}]
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: self.sale("same", tenders=tenders), range(8)))
            others = list(pool.map(lambda n: self.sale(f"key-{n}", tenders=tenders), range(16)))
        self.assertEqual({(code, body["invoice_no"]) for code, body in results}, {(200, "FY26-27/000001")})
        self.assertEqual(sorted(body["invoice_no"][-2:] for _, body in others), [f"{n:02d}" for n in range(2, 18)])
        self.assertEqual(self.rows("SELECT status, COUNT(*) FROM sale_tenders GROUP BY status"), [("settled", 17)])

    def test_page_is_static_and_restricted(self) -> None:
        self.pos.audit.record("x", "x", SCRIPT)
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertNotIn("alert(1)", page)
        policy = self.headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", policy)
        self.assertNotIn("unsafe", policy)
        for path in ("/app.js", "/style.css"):
            status, text = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertNotIn("https://", text)
            self.assertNotIn("innerHTML", text)
            self.assertNotIn("localStorage", text)
        status, manifest = self.request("GET", "/manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(manifest)["display"], "standalone")
        self.assertIn("manifest-src 'self'", policy)

    def test_admin_user_management_endpoints(self) -> None:
        self.pos.auth.register_user("admin1", "synth-admin", Role.ADMIN)
        _, login_body = self.request("POST", "/api/login", {"username": "admin1", "password": "synth-admin"})
        admin_token = login_body["token"]
        self.assertEqual(self.request("GET", "/api/users", token=self.boss_token)[0], 403)
        status, listed = self.request("GET", "/api/users", token=admin_token)
        self.assertEqual(status, 200)
        self.assertIn("admin1", [u["username"] for u in listed["users"]])

        self.assertEqual(
            self.request("POST", "/api/users", {"username": "cash2", "password": "synth-pass-2", "role": "cashier"}, admin_token)[0],
            200,
        )
        self.assertEqual(
            self.request("POST", "/api/users/status", {"username": "cash2", "active": False}, admin_token)[0], 200
        )
        self.assertEqual(self.request("POST", "/api/login", {"username": "cash2", "password": "synth-pass-2"})[0], 401)
        self.assertEqual(
            self.request("POST", "/api/users/status", {"username": "cash2", "active": True}, admin_token)[0], 200
        )
        self.assertEqual(
            self.request("POST", "/api/users/password", {"username": "cash2", "password": "new-pass-456"}, admin_token)[0],
            200,
        )
        self.assertEqual(self.request("POST", "/api/login", {"username": "cash2", "password": "new-pass-456"})[0], 200)

    def test_manual_cash_drawer_open_requires_supervisor_and_audits(self) -> None:
        self.assertEqual(
            self.request("POST", "/api/cash/open-drawer", {"reason": "make change"}, self.cash_token)[0], 403
        )
        status, body = self.request(
            "POST",
            "/api/cash/open-drawer",
            {"reason": "make change", "approver": {"username": "boss1", "password": "synth-pass"}},
            self.cash_token,
        )
        self.assertEqual((status, body["status"], body["approved_by"]), (200, "opened", "boss1"))
        self.assertEqual(self.pos.drawer.open_count, 1)
        self.assertIn(
            ("cash1", "manual_drawer_open", "reason=make change approved_by=boss1"),
            self.rows("SELECT actor, action, detail FROM audit_logs WHERE action = 'manual_drawer_open'"),
        )

    def test_escpos_printer_drawer_and_upi_qr(self) -> None:
        from meridian_pos.peripherals.escpos import (
            ESC_DRAWER_KICK,
            ESC_INIT,
            GS_CUT_PARTIAL,
            EscPosCashDrawer,
            EscPosReceiptPrinter,
            TcpEscPosTransport,
        )
        from meridian_pos.peripherals.hal import PeripheralError, TcpTransportConfig
        from meridian_pos.peripherals.payment_driver import build_upi_qr_uri

        sent: list[bytes] = []

        class _MemTransport:
            def send(self, data: bytes) -> None:
                sent.append(data)

        transport = _MemTransport()
        EscPosReceiptPrinter(transport, paper_mm=58).print_receipt("A" * 40)
        self.assertTrue(sent[0].startswith(ESC_INIT))
        self.assertIn(b"A" * 32, sent[0])
        self.assertNotIn(b"A" * 33, sent[0])
        self.assertTrue(sent[0].endswith(GS_CUT_PARTIAL))

        EscPosCashDrawer(transport).open()
        self.assertEqual(sent[1], ESC_DRAWER_KICK)

        with self.assertRaises(PeripheralError):
            TcpEscPosTransport(TcpTransportConfig("127.0.0.1", 1, timeout_sec=1)).send(b"x")

        uri = build_upi_qr_uri("shop@upi", "Meridian QSR", 12650, "FY26-27/000001")
        self.assertTrue(uri.startswith("upi://pay?"))
        self.assertIn("pa=shop@upi", uri)
        self.assertIn("am=126.50", uri)
        self.assertIn("cu=INR", uri)

    def test_services_wires_escpos_and_qr_webhook_flow(self) -> None:
        from dataclasses import replace
        from meridian_pos.peripherals.escpos import EscPosCashDrawer, EscPosReceiptPrinter
        from meridian_pos.peripherals.hal import AsyncPaymentStatus
        from meridian_pos.peripherals.payment_driver import SimulatedPaymentTerminal
        from meridian_pos.peripherals.simulated_devices import SimulatedCashDrawer, SimulatedReceiptPrinter
        from meridian_pos.runtime.services import build_services
        from tests.support import SECRET

        sim = build_services(self.db, self.config, SECRET)
        self.assertIsInstance(sim.printer, SimulatedReceiptPrinter)
        self.assertIsInstance(sim.drawer, SimulatedCashDrawer)

        tcp = build_services(self.db, replace(self.config, printer_mode="tcp", printer_paper_mm=58), SECRET)
        self.assertIsInstance(tcp.printer, EscPosReceiptPrinter)
        self.assertIsInstance(tcp.drawer, EscPosCashDrawer)

        dev = build_services(self.db, replace(self.config, printer_mode="device_file"), SECRET)
        self.assertIsInstance(dev.printer, EscPosReceiptPrinter)
        self.assertIsInstance(dev.drawer, EscPosCashDrawer)

        term = SimulatedPaymentTerminal()
        events = []
        pending = term.initiate_qr_payment(12650, "QR-REF-1", vpa="shop@upi", on_update=events.append)
        self.assertEqual(pending.status, AsyncPaymentStatus.PENDING)
        self.assertEqual(term.poll_qr_payment("QR-REF-1").status, AsyncPaymentStatus.PENDING)
        approved = term.handle_payment_webhook("QR-REF-1", AsyncPaymentStatus.APPROVED)
        self.assertEqual(approved.status, AsyncPaymentStatus.APPROVED)
        self.assertTrue(approved.approval_code)
        self.assertEqual(len(events), 1)
        self.assertIn("QR-REF-1", term.open_references())


class TestWorkflows(WebTestCase):
    def run_workflow(self, name: str, **params):
        return self.request("POST", "/api/workflows/execute", {"workflow": name, "params": params}, self.boss_token)

    def test_business_date_is_validated_and_survives_restart(self) -> None:
        other_day = "2099-12-30"  # Never today, because the last step returns to the real date.
        self.pos.shifts.close_shift(self.cashier)
        for bad in (SCRIPT, "2026-02-30", 5):
            self.assertEqual(self.run_workflow("OpenBusinessDay", business_date=bad)[0], 400)
        self.assertEqual(self.run_workflow("OpenBusinessDay", business_date=other_day)[0], 200)
        self.web.stop()
        self.start()
        self.assertEqual(self.request("GET", "/health")[1]["business_date"], other_day)
        self.assertEqual(self.run_workflow("ToggleAutoBusinessDay")[1]["auto_business_day"], True)
        self.assertNotEqual(self.request("GET", "/health")[1]["business_date"], other_day)

    def test_open_shift_sets_the_business_date(self) -> None:
        self.assertEqual(self.request("GET", "/health")[1]["business_date"], DAY)
        self.assertEqual(self.run_workflow("OpenBusinessDay", business_date="2026-12-30")[0], 409)

    def test_nodes_and_audit(self) -> None:
        beat = {"terminal_id": "IN00101-KVS01", "role": "KVS", "ip_address": "192.0.2.5"}
        self.assertEqual(self.request("POST", "/api/nodes/heartbeat", beat, self.boss_token)[0], 200)
        for bad in ({**beat, "terminal_id": SCRIPT}, {**beat, "ip_address": "x"}, {}):
            self.assertEqual(self.request("POST", "/api/nodes/heartbeat", bad, self.boss_token)[0], 400)
        with self.db.transaction() as conn:
            conn.execute("UPDATE terminals SET last_heartbeat = '2020-01-01T00:00:00+00:00' WHERE role = 'KVS'")
        nodes = self.run_workflow("GetNodeStatusList")[1]["nodes"]
        self.assertEqual([(n["role"], n["status"]) for n in nodes], [("KVS", "offline"), ("POS", "online")])
        self.assertEqual(self.run_workflow("FilterAuditLogs", limit="x")[0], 400)
        self.assertEqual(len(self.run_workflow("FilterAuditLogs", limit=1)[1]["logs"]), 1)
        self.assertEqual(self.run_workflow("Nope")[0], 400)


class TestKitchen(WebTestCase):
    def board(self, screen: str) -> list[tuple[str, str]]:
        status, body = self.request("GET", f"/api/kitchen?screen={screen}", token=self.cash_token)
        self.assertEqual(status, 200)
        return [(order["order_no"], order["status"]) for order in body["orders"]]

    def bump(self, order_id: str, status: str):
        body = {"workflow": "BumpOrder", "params": {"order_id": order_id, "from_status": status}}
        return self.request("POST", "/api/workflows/execute", body, self.cash_token)

    def test_order_moves_through_the_kitchen(self) -> None:
        order_id = self.sale()[1]["sale_id"]
        self.assertEqual((self.board("KVS"), self.board("ORB")), ([("001", "queued")], []))
        self.assertEqual(self.bump(order_id, "queued")[1]["status"], "preparing")
        self.assertEqual(self.bump(order_id, "queued")[0], 409)  # A double press moves it once.
        self.assertEqual(self.board("ORB"), [("001", "preparing")])
        self.assertEqual(self.bump(order_id, "preparing")[1]["status"], "ready")
        self.assertEqual(self.bump(order_id, "ready")[1]["status"], "served")
        self.assertEqual((self.board("KVS"), self.board("ORB")), ([], []))
        self.assertEqual(self.bump(order_id, "served")[0], 400)
        self.assertEqual(self.request("GET", "/api/kitchen?screen=X", token=self.cash_token)[0], 400)

    def test_failed_sale_makes_no_order_and_void_removes_it(self) -> None:
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=RuntimeError("full")):
            self.assertEqual(self.sale()[0], 409)
        self.assertEqual(self.board("KVS"), [])
        sale = self.sale()[1]
        self.pos.returns.void_sale(self.boss, self.shift, sale["invoice_no"], "x", "v1")
        self.assertEqual(self.board("KVS"), [])


class TestPaymentRaces(SaleTestCase):
    def test_recovery_during_authorization_cannot_leave_a_charge(self) -> None:
        authorize = self.terminal.authorize

        def recover_then_authorize(*args):
            self.pos.sales.recover_incomplete_sales()  # Another process starts while the customer pays.
            return authorize(*args)

        with mock.patch.object(self.terminal, "authorize", side_effect=recover_then_authorize):
            with self.assertRaises(RuntimeError):
                self.sell(self.cart(("BGR", 1)), [Tender("card", 12600)])
        self.assertEqual(self.terminal.open_references(), set())
        self.assertEqual(self.rows("SELECT * FROM sales"), [])

    def test_payment_voided_before_commit_stops_the_sale(self) -> None:
        def void_everything() -> None:
            worker = threading.Thread(target=self.pos.sales.recover_incomplete_sales)
            worker.start()
            worker.join()

        with self.assertRaises(RuntimeError):
            self.sell(self.cart(("BGR", 1)), [Tender("card", 12600)], before_commit_hook=void_everything)
        self.assertEqual(self.terminal.open_references(), set())
        self.assertEqual(self.rows("SELECT * FROM idc_queue"), [])


if __name__ == "__main__":
    unittest.main()

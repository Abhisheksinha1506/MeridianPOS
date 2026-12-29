"""Tests for signed IDC over TLS, background sending, and signed store sync."""

from __future__ import annotations

import json
import socket
import tempfile
import time
import unittest
from pathlib import Path

from meridian_pos.core import (
    AuditLogger,
    DatabaseManager,
    SecurityError,
    client_tls_context,
    load_store_config,
    server_tls_context,
    generate_manifest_keypair,
    sign_manifest,
    verify_manifest,
)
from meridian_pos.runtime import BootSynchronizer, CatalogRepository, sign_store_share
from meridian_pos.transfer import IDCSender, IDCTargetServer, IDCTransferClient, sign_batch

from .support import CATALOG, CONFIG_PATH, create_certificate

KEY = b"synthetic-idc-key-0123456789abcdef"
OTHER_KEY = b"synthetic-other-key-0123456789abcd"
TERMINAL = "IN00101-POS01"


class TransferTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)
        self.audit = AuditLogger(self.db)

    def start_server(self, **kwargs) -> IDCTargetServer:
        server = IDCTargetServer(**kwargs)
        server.start()
        self.addCleanup(server.stop)
        return server

    def client(self, port: int, host: str = "127.0.0.1", **kwargs) -> IDCTransferClient:
        return IDCTransferClient(self.db, self.audit, host, port, timeout_sec=2, **kwargs)

    def statuses(self) -> list[str]:
        with self.db.transaction() as conn:
            return [row[0] for row in conn.execute("SELECT status FROM idc_queue ORDER BY rowid")]


class TestSecureIDC(TransferTestCase):
    def test_signed_batches_over_tls(self) -> None:
        certificate, private_key = create_certificate(self.tmp)
        server = self.start_server(keys={TERMINAL: KEY}, tls=server_tls_context(certificate, private_key))
        client = self.client(server.port, key=KEY, tls=client_tls_context(certificate))
        for number in range(3):
            client.enqueue(TERMINAL, {"number": number})
        self.assertEqual(client.flush_pending(), (3, 0))
        self.assertEqual([b["number"] for b in server.received_batches], [0, 1, 2])

        # A client that does not trust the certificate, and one without TLS, deliver nothing.
        client.enqueue(TERMINAL, {"number": 3})
        for tls in (client_tls_context(None), None):
            self.assertEqual(self.client(server.port, key=KEY, tls=tls).flush_pending(), (0, 1))
        self.assertEqual(len(server.received_batches), 3)

    def test_wrong_key_unsigned_and_unknown_terminal_are_refused(self) -> None:
        server = self.start_server(keys={TERMINAL: KEY})
        client = self.client(server.port, key=OTHER_KEY)
        client.enqueue(TERMINAL, {"n": 1})
        client.enqueue("IN00101-POS09", {"n": 2})
        self.assertEqual(client.flush_pending(), (0, 1))
        self.assertEqual(self.client(server.port).flush_pending(), (0, 1))
        self.assertEqual(server.received_batches, [])
        self.assertEqual(self.client(server.port, key=KEY).flush_pending(), (1, 1))

    def test_tampered_payload_is_refused(self) -> None:
        server = self.start_server(keys={TERMINAL: KEY})

        def send(line: str) -> str:
            with socket.create_connection(("127.0.0.1", server.port), timeout=2) as sock:
                sock.sendall(line.encode() + b"\n")
                return sock.recv(64).decode().strip()

        body = json.dumps({"batch_id": "b1", "terminal_id": TERMINAL, "total_paise": 100})
        envelope = sign_batch(TERMINAL, body, KEY)
        self.assertEqual(send(envelope.replace("100", "999")), "ERR_AUTH")
        self.assertEqual(send(body), "ERR_AUTH")
        self.assertEqual(send("[]"), "ERR_AUTH")
        self.assertEqual(send(envelope), "ACK")
        # A valid key must not be able to speak for another terminal.
        other = json.dumps({"batch_id": "b2", "terminal_id": "IN00101-POS02"})
        self.assertEqual(send(sign_batch(TERMINAL, other, KEY)), "ERR_AUTH")

    def test_non_loopback_needs_tls_and_key(self) -> None:
        certificate, private_key = create_certificate(self.tmp)
        tls = client_tls_context(certificate)
        for kwargs in ({}, {"key": KEY}, {"tls": tls}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(SecurityError):
                self.client(8888, host="192.0.2.10", **kwargs)
        self.client(8888, host="192.0.2.10", key=KEY, tls=tls)
        server_tls = server_tls_context(certificate, private_key)
        for kwargs in ({}, {"keys": {TERMINAL: KEY}}, {"tls": server_tls}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaises(SecurityError):
                IDCTargetServer(host="0.0.0.0", **kwargs)

    def test_order_is_kept_and_rejected_batch_does_not_block(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        client = self.client(free_port)
        for number in range(3):
            client.enqueue(TERMINAL, {"number": number})
        self.assertEqual(client.flush_pending(), (0, 1))  # Offline: stop at the first batch.
        self.assertEqual(self.statuses(), ["failed", "pending", "pending"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE idc_queue SET payload_json = 'broken' WHERE rowid = 1")
        server = self.start_server(port=free_port)
        self.assertEqual(client.flush_pending(), (2, 1))
        self.assertEqual(self.statuses(), ["rejected", "sent", "sent"])
        self.assertEqual([b["number"] for b in server.received_batches], [1, 2])

    def test_sender_backs_off_and_recovers(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        client = self.client(free_port)
        client.enqueue(TERMINAL, {"n": 1})
        sender = IDCSender(client, self.audit, interval_sec=0.02, max_backoff_sec=0.1)
        self.assertEqual([sender.delay_after(n) for n in range(5)], [0.02, 0.04, 0.08, 0.1, 0.1])
        sender.start()
        self.addCleanup(sender.stop)
        deadline = time.monotonic() + 15  # Windows needs about 2 seconds to report a closed port.
        while not any(r["action"] == "idc_offline" for r in self.audit.query()) and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)
        server = self.start_server(port=free_port)
        deadline = time.monotonic() + 15
        while not server.received_batches and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(server.received_batches), 1)
        sender.stop()
        failures = [r for r in self.audit.query() if r["action"] == "idc_offline"]
        self.assertEqual(len(failures), 1)  # One event per outage, not one per attempt.


class TestSignedSync(TransferTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.share = self.tmp / "share"
        self.runtime = self.tmp / "runtime"
        shared = self.share / "STORE_CONFIG"
        (shared / "Global_Config").mkdir(parents=True)
        (shared / "POS01").mkdir()
        (shared / "POS02").mkdir()
        (shared / "Global_Config" / "catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
        (shared / "POS01" / "terminal.ini").write_text("one", encoding="utf-8")
        (shared / "POS02" / "terminal.ini").write_text("two", encoding="utf-8")
        self.catalog = CatalogRepository(self.db)
        self.sync = BootSynchronizer(load_store_config(CONFIG_PATH), self.audit, self.db, KEY)

    def run_sync(self):
        return self.sync.run(self.share, self.runtime, [])

    def test_manifest_signature(self) -> None:
        document = sign_manifest("update", {"a": 1}, KEY)
        self.assertEqual(verify_manifest("update", document, KEY), {"a": 1})
        for kind, doc, key in (
            ("store_config", document, KEY),
            ("update", document, OTHER_KEY),
            ("update", {**document, "payload": {"a": 2}}, KEY),
            ("update", {}, KEY),
            ("update", [], KEY),
        ):
            with self.assertRaises(SecurityError):
                verify_manifest(kind, doc, key)

    def test_ed25519_asymmetric_manifest_signing_and_public_key_refusal(self) -> None:
        priv, pub = generate_manifest_keypair()
        _, other_pub = generate_manifest_keypair()
        document = sign_manifest("update", {"version": 1, "items": ["a"]}, priv)
        self.assertTrue(document["signature"].startswith("ed25519:"))
        self.assertEqual(verify_manifest("update", document, pub), {"version": 1, "items": ["a"]})
        with self.assertRaises(SecurityError):
            sign_manifest("update", {"version": 2}, pub)
        for kind, doc, key in (
            ("store_config", document, pub),
            ("update", document, other_pub),
            ("update", document, KEY),
            ("update", {**document, "payload": {"version": 2}}, pub),
            ("update", sign_manifest("update", {"a": 1}, KEY), pub),
        ):
            with self.assertRaises(SecurityError):
                verify_manifest(kind, doc, key)

    def test_signed_share_is_applied_for_this_terminal(self) -> None:
        sign_store_share(self.share, 1, KEY)
        result = self.run_sync()
        self.assertEqual(result.configs_synced, 2)
        self.assertEqual((self.runtime / "terminal.ini").read_text(encoding="utf-8"), "one")
        self.assertEqual([p.sku for p in self.catalog.list_products()], ["BGR", "COLA", "MEAL"])

    def test_unsigned_changed_or_older_share_changes_nothing(self) -> None:
        def assert_refused() -> None:
            with self.assertRaises(SecurityError):
                self.run_sync()
            self.assertFalse(self.runtime.exists())
            self.assertEqual(self.catalog.list_products(), [])

        assert_refused()
        sign_store_share(self.share, 1, OTHER_KEY)
        assert_refused()
        sign_store_share(self.share, 1, KEY)
        (self.share / "STORE_CONFIG" / "Global_Config" / "catalog.json").write_text("{}", encoding="utf-8")
        assert_refused()

    def test_older_version_is_refused(self) -> None:
        sign_store_share(self.share, 5, KEY)
        self.run_sync()
        sign_store_share(self.share, 4, KEY)
        with self.assertRaises(SecurityError):
            self.run_sync()

    def test_manifest_cannot_write_outside_runtime(self) -> None:
        (self.share / "evil.txt").write_text("x", encoding="utf-8")
        payload = {"version": 1, "files": {"Global_Config/../../evil.txt": "0" * 64}}
        (self.share / "STORE_CONFIG" / "manifest.json").write_text(
            json.dumps(sign_manifest("store_config", payload, KEY)), encoding="utf-8"
        )
        with self.assertRaises(SecurityError):
            self.run_sync()


if __name__ == "__main__":
    unittest.main()

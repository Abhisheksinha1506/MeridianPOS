"""Store-and-forward IDC transfer client with SQLite retry queue and TCP receiver."""

from __future__ import annotations

import hmac
import json
import logging
import os
import socket
import socketserver
import sqlite3
import ssl
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..core.security import SecurityError, load_secret
from ..core.signing import CONNECTION_BACKLOG, LOOPBACK_HOSTS, client_tls_context, hmac_hex

logger = logging.getLogger("meridian_pos.transfer")

IDC_KEY_ENV = "MERIDIAN_IDC_KEY"


def enqueue_batch(conn: sqlite3.Connection, terminal_id: str, batch_id: str, payload: dict[str, Any]) -> None:
    """Queue an IDC batch inside the caller's open transaction.

    The batch_id is added to the payload so the receiver can discard resent batches.
    Raises sqlite3.IntegrityError if the batch_id is already queued.
    """
    conn.execute(
        """
        INSERT INTO idc_queue (batch_id, terminal_id, payload_json, status, attempts, created_at)
        VALUES (?, ?, ?, 'pending', 0, ?)
        """,
        (
            batch_id,
            terminal_id,
            json.dumps({**payload, "batch_id": batch_id}),
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def prune_sent(db: DatabaseManager, history_days: int) -> int:
    """Delete delivered batches older than history_days and return how many. Every other batch is kept."""
    if history_days < 1:
        raise ValueError("Batch history must be at least one day.")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=history_days)).isoformat()
    with db.transaction(immediate=True) as conn:
        return conn.execute("DELETE FROM idc_queue WHERE status = 'sent' AND sent_at < ?", (cutoff,)).rowcount


MAX_BATCH_BYTES = 4 * 1024 * 1024
# Replies that reject one batch for good. Any other failure means the receiver is unusable for now.
BATCH_REJECTIONS = frozenset({"ERR_EMPTY", "ERR_JSON", "ERR_BATCH_ID", "ERR_SIZE"})
SIGNATURE_PURPOSE = "idc"


def sign_batch(terminal_id: str, body: str, key: bytes) -> str:
    """Return a one-line envelope with the batch body and its HMAC for this terminal."""
    signature = hmac_hex(key, f"{SIGNATURE_PURPOSE}:{terminal_id}", body)
    return json.dumps({"terminal_id": terminal_id, "body": body, "signature": signature})


class _IDCHandler(socketserver.StreamRequestHandler):
    timeout = 10  # Seconds without data before a connection is dropped.

    def setup(self) -> None:
        tls = self.server.tls  # type: ignore[attr-defined]
        if tls is not None:  # The handshake runs here so that a slow client cannot block other clients.
            self.request.settimeout(self.timeout)
            self.request = tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def handle(self) -> None:
        self.wfile.write(self._receive().encode("ascii") + b"\n")

    def finish(self) -> None:
        super().finish()
        if self.server.tls is not None:  # type: ignore[attr-defined]
            self.request.close()

    def _receive(self) -> str:
        line = self.rfile.readline(MAX_BATCH_BYTES + 1)
        if len(line) > MAX_BATCH_BYTES:
            return "ERR_SIZE"
        raw = line.decode("utf-8", errors="replace").strip()
        if not raw:
            return "ERR_EMPTY"
        keys = self.server.keys  # type: ignore[attr-defined]
        terminal_id = None
        if keys is not None:
            try:
                envelope = json.loads(raw)
                terminal_id, raw = envelope["terminal_id"], envelope["body"]
                expected = hmac_hex(keys[terminal_id], f"{SIGNATURE_PURPOSE}:{terminal_id}", raw)
                if not hmac.compare_digest(expected.encode(), envelope["signature"].encode()):
                    return "ERR_AUTH"
            except (ValueError, KeyError, TypeError, AttributeError):
                return "ERR_AUTH"
        try:
            payload = json.loads(raw)
            batch_id = payload["batch_id"]
            if not isinstance(batch_id, str):
                return "ERR_BATCH_ID"
        except json.JSONDecodeError:
            return "ERR_JSON"
        except (KeyError, TypeError):
            return "ERR_BATCH_ID"
        if keys is not None and payload.get("terminal_id", terminal_id) != terminal_id:
            return "ERR_AUTH"
        # A resend after a lost ACK keeps the first copy and is acknowledged again.
        try:
            self.server.save_batch(terminal_id or "", batch_id, payload)  # type: ignore[attr-defined]
        except sqlite3.Error as exc:
            logger.error("IDC batch %s was not saved: %s", batch_id, exc)
            return "ERR_STORAGE"  # Not a rejection, so the terminal keeps the batch and tries again.
        return "ACK"


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = CONNECTION_BACKLOG

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.warning("IDC connection from %s failed: %s", client_address[0], sys.exc_info()[1])


class IDCTargetServer:
    """TCP receiver for the batches of the store's terminals.

    With a database each batch is committed to received_batches before it is acknowledged.
    Without one, batches stay in memory, which is for tests only.

    keys maps terminal IDs to their HMAC keys. If keys is None, unsigned batches are accepted,
    which is allowed on loopback only.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        keys: dict[str, bytes] | None = None,
        tls: ssl.SSLContext | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        if host not in LOOPBACK_HOSTS and (not keys or tls is None):
            raise SecurityError(f"Refusing non-loopback bind '{host}': terminal keys and TLS are required.")
        self._server = _ThreadedTCPServer((host, port), _IDCHandler)
        self._db = db
        self._memory: dict[tuple[str, str], dict[str, Any]] = {}
        self._server.save_batch = self._save_batch  # type: ignore[attr-defined]
        self._server.keys = keys  # type: ignore[attr-defined]
        self._server.tls = tls  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def received_batches(self) -> list[dict[str, Any]]:
        """Every received batch, oldest first."""
        if self._db is None:
            return list(self._memory.values())
        with self._db.transaction() as conn:
            rows = conn.execute("SELECT payload_json FROM received_batches ORDER BY rowid").fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def _save_batch(self, terminal_id: str, batch_id: str, payload: dict[str, Any]) -> None:
        if self._db is None:
            self._memory.setdefault((terminal_id, batch_id), payload)
            return
        with self._db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO received_batches (terminal_id, batch_id, payload_json, received_at) "
                "VALUES (?, ?, ?, ?)",
                (terminal_id, batch_id, json.dumps(payload), datetime.now(timezone.utc).isoformat()),
            )

    def start(self) -> None:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class IDCTransferClient:
    """Queues POS transaction batches in SQLite and delivers them in order with retry tracking.

    With a key each batch is signed; with a tls context the connection is encrypted.
    A target outside this machine needs both.
    """

    def __init__(
        self,
        db: DatabaseManager,
        audit: AuditLogger,
        target_host: str,
        target_port: int,
        timeout_sec: float = 3.0,
        key: bytes | None = None,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        if target_host not in LOOPBACK_HOSTS and (key is None or tls is None):
            raise SecurityError(f"Refusing non-loopback IDC target '{target_host}': a terminal key and TLS are required.")
        self._db = db
        self._audit = audit
        self._host = target_host
        self._port = target_port
        self._timeout = timeout_sec
        self._key = key
        self._tls = tls
        self.offline = False  # True while the last flush stopped because the receiver was unusable.

    def enqueue(self, terminal_id: str, payload: dict[str, Any]) -> str:
        """Persist a new IDC batch to the outbound queue."""
        batch_id = str(uuid.uuid4())
        with self._db.transaction() as conn:
            enqueue_batch(conn, terminal_id, batch_id, payload)
        return batch_id

    def flush_pending(self) -> tuple[int, int]:
        """Send queued batches in order. Returns (sent_count, failed_count).

        Sending stops at the first batch if the receiver is offline or refuses this terminal, so
        order is kept. A batch that the receiver rejects as invalid is marked 'rejected' and skipped.
        """
        with self._db.transaction() as conn:
            batch_ids = [
                row[0]
                for row in conn.execute("SELECT batch_id FROM idc_queue WHERE status IN ('pending', 'failed') ORDER BY rowid")
            ]
        sent_count = 0
        failed_count = 0
        for batch_id in batch_ids:
            with self._db.transaction() as conn:
                row = conn.execute(
                    "SELECT terminal_id, payload_json FROM idc_queue WHERE batch_id = ?", (batch_id,)
                ).fetchone()
            try:
                reply = self._send(row["terminal_id"], row["payload_json"])
            except (OSError, ValueError) as exc:
                reply = f"{type(exc).__name__}: {exc}"
            if reply == "ACK":
                self._mark(batch_id, "sent", None)
                self.offline = False
                sent_count += 1
                continue
            failed_count += 1
            if reply in BATCH_REJECTIONS:
                self._mark(batch_id, "rejected", reply)
                self._audit.record("transfer", "idc_rejected", f"Batch {batch_id}: {reply}", level="ERROR")
                continue
            self._mark(batch_id, "failed", reply)
            if not self.offline:  # One event per outage, not one per attempt.
                self._audit.record("transfer", "idc_offline", f"Batch {batch_id} waits: {reply}", level="WARNING")
            self.offline = True
            break
        return sent_count, failed_count

    def retry_rejected(self) -> int:
        """Queue rejected batches again and return their number."""
        with self._db.transaction(immediate=True) as conn:
            return conn.execute("UPDATE idc_queue SET status = 'pending' WHERE status = 'rejected'").rowcount

    def _send(self, terminal_id: str, body: str) -> str:
        line = body if self._key is None else sign_batch(terminal_id, body, self._key)
        with socket.create_connection((self._host, self._port), timeout=self._timeout) as raw:
            sock = raw if self._tls is None else self._tls.wrap_socket(raw, server_hostname=self._host)
            with sock, sock.makefile("rb") as reader:
                sock.sendall(line.encode("utf-8") + b"\n")
                return reader.readline(64).decode("ascii", errors="replace").strip() or "No reply"

    def _mark(self, batch_id: str, status: str, error: str | None) -> None:
        sent_at = datetime.now(timezone.utc).isoformat() if status == "sent" else None
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE idc_queue SET status = ?, attempts = attempts + 1, last_error = ?, sent_at = ? WHERE batch_id = ?",
                (status, error, sent_at, batch_id),
            )


def build_idc_client(config: StoreConfig, db: DatabaseManager, audit: AuditLogger) -> IDCTransferClient:
    """Create the client for the configured target, with its terminal key and TLS settings.

    Raises SecurityError if a configured key is missing, or if a remote target has no key or TLS.
    """
    key = None
    if config.idc_key_file or os.getenv(IDC_KEY_ENV) is not None:
        key = load_secret(IDC_KEY_ENV, Path(config.idc_key_file))
    tls = client_tls_context(config.idc_ca_file or None) if config.idc_tls else None
    return IDCTransferClient(db, audit, config.idc_target_host, config.idc_target_port, key=key, tls=tls)


class IDCSender:
    """Sends queued batches from a background thread and waits longer after each failure."""

    def __init__(
        self, client: IDCTransferClient, audit: AuditLogger, interval_sec: float = 5.0, max_backoff_sec: float = 300.0
    ) -> None:
        self._client = client
        self._audit = audit
        self._interval = interval_sec
        self._max_backoff = max_backoff_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def delay_after(self, failures: int) -> float:
        """Return the wait in seconds after this many failures in a row."""
        return min(self._interval * 2 ** min(failures, 30), self._max_backoff)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="idc-sender", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop after the current batch. Unsent batches stay queued."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                self._client.flush_pending()
                failures = failures + 1 if self._client.offline else 0
            except Exception as exc:  # The thread must survive, for example, a locked database.
                failures += 1
                logger.error("IDC sender error: %s", exc)
            self._stop.wait(self.delay_after(failures))

#!/usr/bin/env python3
"""Disaster recovery drill in a temporary folder. It never touches the real store data.

1. Kill the running server with SIGKILL between sales; no sale may be lost and no invoice number reused.
2. Back up, damage the database, restore it, and compare every table.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from meridian_pos.core import DatabaseManager, Role  # noqa: E402
from meridian_pos.core.security import DBAuthManager  # noqa: E402
from meridian_pos.runtime import CatalogRepository  # noqa: E402

DAY = "2026-12-27"
PASSWORD = "synthetic-drill-pass"
SALE_THREADS = 4
SALES_BEFORE_KILL = 20


def check(condition: bool, message: str) -> None:
    print(f"{'PASS' if condition else 'FAIL'}: {message}", flush=True)
    if not condition:
        sys.exit(1)


class Store:
    """A throw-away store with its own config, database, and server process."""

    def __init__(self, folder: Path) -> None:
        self.db = folder / "pos.db"
        config = folder / "store.ini"
        text = (ROOT / "config" / "store_default.ini").read_text(encoding="utf-8")
        config.write_text(text.replace("= data/", f"= {folder}/"), encoding="utf-8")
        self.command = [sys.executable, "-m", "meridian_pos", "--config", str(config), "--db", str(self.db)]
        # The drill sells by card without a person who could confirm the payments.
        self.environment = {**os.environ, "PYTHONPATH": str(ROOT), "MERIDIAN_PAYMENT_MODE": "simulated"}
        self.token = ""

    def run(self, *args: str) -> int:
        """Run a CLI command and return its exit code."""
        return subprocess.run(
            [*self.command, *args], env=self.environment, capture_output=True, timeout=60, check=False
        ).returncode

    def start(self) -> None:
        self.server = subprocess.Popen(
            [*self.command, "waystation", "--port", "0"],
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        line = next((text for text in self.server.stdout if "listening" in text), "")
        check("http://" in line, "server started")
        self.url = line.split()[3]
        self.token = self.call("/api/login", {"username": "drill", "password": PASSWORD})["token"]

    def kill(self) -> None:
        self.server.kill()  # SIGKILL on Linux, TerminateProcess on Windows.
        self.server.wait()
        self.server.stdout.close()

    def call(self, path: str, body: dict) -> dict:
        request = urllib.request.Request(
            self.url + path, data=json.dumps(body).encode(), headers={"Authorization": f"Bearer {self.token}"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def sell(self, key: str) -> str:
        """Sell one burger by card and return the invoice number."""
        lines = [{"sku": "QSR-BGR-01", "quantity": 1}]
        total = self.call("/api/cart/price", {"lines": lines})["total_paise"]
        tenders = [{"type": "card", "amount_paise": total}]
        return self.call("/api/sales", {"lines": lines, "tenders": tenders, "idempotency_key": key})["invoice_no"]


def snapshot(path: Path) -> dict[str, list[tuple]]:
    """Return all rows except the audit log, which grows with every command."""
    db = DatabaseManager(path)
    try:
        with db.transaction() as conn:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {
                table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
                for table in tables
                if table not in ("audit_logs", "sqlite_sequence")
            }
    finally:
        db.close()


def kill_drill(store: Store) -> None:
    confirmed: dict[str, str] = {}

    def keep_selling(worker: int) -> None:
        number = 0
        while True:
            key = f"{worker}-{number}"
            try:
                confirmed[key] = store.sell(key)
            except (OSError, ValueError, http.client.HTTPException):  # The server was killed, perhaps in the middle of a reply.
                return
            number += 1

    store.start()
    store.call("/api/shift/open", {"business_date": DAY, "opening_float_paise": 0})
    workers = [threading.Thread(target=keep_selling, args=(n,), daemon=True) for n in range(SALE_THREADS)]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + 30
    while len(confirmed) < SALES_BEFORE_KILL and time.monotonic() < deadline:
        time.sleep(0.01)
    store.kill()
    for worker in workers:
        worker.join(timeout=30)
    check(len(confirmed) >= SALES_BEFORE_KILL, f"server killed after {len(confirmed)} confirmed sales")

    check(store.run("recover") == 0, "recovery finished")
    store.start()
    check(all(store.sell(key) == invoice for key, invoice in confirmed.items()), "a retry returns the first invoice")
    store.sell("after-restart")
    store.kill()

    db = DatabaseManager(store.db)
    with db.transaction() as conn:
        numbers = [int(row[0][-6:]) for row in conn.execute("SELECT invoice_no FROM sales ORDER BY invoice_no")]
        unsettled = conn.execute("SELECT COUNT(*) FROM sale_tenders WHERE status <> 'settled'").fetchone()[0]
        queued = conn.execute("SELECT COUNT(*) FROM idc_queue").fetchone()[0]
    db.close()
    check(numbers == list(range(1, len(numbers) + 1)), f"{len(numbers)} invoice numbers without gap or duplicate")
    check(unsettled == 0, "no payment without a sale")
    check(queued == len(numbers), "every sale is queued for IDC once")


def restore_drill(store: Store, folder: Path) -> None:
    before = snapshot(store.db)
    check(store.run("backup") == 0, "backup written")
    [backup] = (folder / "backups").glob("*.db")
    with store.db.open("r+b") as handle:
        handle.write(b"\0" * 8192)
    check(store.run("recover") == 1, "damaged database is refused")
    check(store.run("restore", "--from", str(backup)) == 0, "backup restored")
    check(store.run("recover") == 0, "restored database passes the check")
    check(snapshot(store.db) == before, "all restored tables match")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        store = Store(folder)
        db = DatabaseManager(store.db)
        DBAuthManager(db).register_user("drill", PASSWORD, Role.SUPERVISOR)
        CatalogRepository(db).seed_sample_qsr_catalog()
        db.close()
        kill_drill(store)
        restore_drill(store, folder)
    print("Disaster recovery drill passed.")


if __name__ == "__main__":
    main()

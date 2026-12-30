"""SQLite persistence layer and schema management for MeridianPOS."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS terminals (
    terminal_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    market TEXT NOT NULL,
    role TEXT NOT NULL,
    ip_address TEXT NOT NULL,
    image_version TEXT NOT NULL,
    status TEXT NOT NULL,
    business_date TEXT NOT NULL,
    last_heartbeat TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provisioning_runs (
    run_id TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL,
    profile_name TEXT NOT NULL,
    status TEXT NOT NULL,
    reboot_required INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    details_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS update_ledger (
    package_id TEXT PRIMARY KEY,
    version TEXT NOT NULL,
    status TEXT NOT NULL,
    checksum TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- *_cents columns hold minor currency units (paise for INR).
CREATE TABLE IF NOT EXISTS fiscal_z_reports (
    z_no INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    receipt_count INTEGER NOT NULL,
    void_count INTEGER NOT NULL,
    gross_cents INTEGER NOT NULL,
    tax_cents INTEGER NOT NULL,
    cumulative_gross_cents INTEGER NOT NULL,
    cumulative_tax_cents INTEGER NOT NULL,
    xml_payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Earlier versions could write several reports per date for terminal 'UNKNOWN'; those rows stay valid.
CREATE UNIQUE INDEX IF NOT EXISTS idx_z_reports_terminal_date
    ON fiscal_z_reports (terminal_id, business_date) WHERE terminal_id <> 'UNKNOWN';

CREATE TABLE IF NOT EXISTS idc_queue (
    batch_id TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    level TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_salt BLOB NOT NULL,
    password_hash BLOB NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    unit_price_paise INTEGER NOT NULL,
    gst_rate_bps INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS shifts (
    shift_id TEXT PRIMARY KEY,
    terminal_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    business_date TEXT NOT NULL,
    status TEXT NOT NULL,
    opening_float_paise INTEGER NOT NULL,
    closing_cash_paise INTEGER,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS invoice_sequences (
    financial_year TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sales (
    sale_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    invoice_no TEXT UNIQUE,
    financial_year TEXT,
    shift_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    operator TEXT NOT NULL,
    status TEXT NOT NULL,
    subtotal_paise INTEGER NOT NULL,
    cgst_paise INTEGER NOT NULL,
    sgst_paise INTEGER NOT NULL,
    total_paise INTEGER NOT NULL,
    tendered_paise INTEGER NOT NULL DEFAULT 0,
    change_paise INTEGER NOT NULL DEFAULT 0,
    items_json TEXT NOT NULL,
    receipt_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    committed_at TEXT
);
"""


SALES_FEATURES_SQL = """
CREATE TABLE product_modifiers (
    sku TEXT NOT NULL,
    modifier_id TEXT NOT NULL,
    name TEXT NOT NULL,
    price_delta_paise INTEGER NOT NULL,
    PRIMARY KEY (sku, modifier_id)
);
CREATE TABLE combo_meals (
    combo_sku TEXT NOT NULL,
    component_sku TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    PRIMARY KEY (combo_sku, component_sku)
);
CREATE TABLE sale_tenders (
    tender_id TEXT PRIMARY KEY,
    sale_id TEXT NOT NULL,
    tender_type TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    status TEXT NOT NULL,
    approval_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX idx_sale_tenders_sale ON sale_tenders (sale_id);
ALTER TABLE sales ADD COLUMN discount_paise INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN discount_approved_by TEXT;
INSERT INTO sale_tenders (tender_id, sale_id, tender_type, amount_paise, status, created_at)
    SELECT 'legacy-' || sale_id, sale_id, 'cash', total_paise, 'settled', committed_at
    FROM sales WHERE status = 'committed';
"""

RETURNS_CASH_STOCK_SQL = """
CREATE TABLE credit_note_sequences (
    financial_year TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL
);
CREATE TABLE sale_returns (
    return_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    credit_note_no TEXT UNIQUE,
    financial_year TEXT,
    sale_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    shift_id TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    operator TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    subtotal_paise INTEGER NOT NULL,
    cgst_paise INTEGER NOT NULL,
    sgst_paise INTEGER NOT NULL,
    total_paise INTEGER NOT NULL,
    items_json TEXT NOT NULL,
    receipt_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    committed_at TEXT
);
CREATE INDEX idx_sale_returns_sale ON sale_returns (sale_id);
CREATE TABLE return_tenders (
    refund_id TEXT PRIMARY KEY,
    return_id TEXT NOT NULL,
    sale_tender_id TEXT NOT NULL,
    tender_type TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    status TEXT NOT NULL,
    approval_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX idx_return_tenders_return ON return_tenders (return_id);
CREATE INDEX idx_return_tenders_sale_tender ON return_tenders (sale_tender_id);
CREATE TABLE cash_movements (
    movement_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    shift_id TEXT NOT NULL,
    movement_type TEXT NOT NULL,
    amount_paise INTEGER NOT NULL,
    reason TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_cash_movements_shift ON cash_movements (shift_id);
CREATE TABLE stock_items (
    sku TEXT PRIMARY KEY,
    on_hand INTEGER NOT NULL,
    low_threshold INTEGER NOT NULL
);
CREATE TABLE stock_movements (
    movement_id TEXT PRIMARY KEY,
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    reason TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL
);
ALTER TABLE shifts ADD COLUMN counted_cash_paise INTEGER;
ALTER TABLE shifts ADD COLUMN variance_paise INTEGER;
"""

APP_STATE_SQL = """
CREATE TABLE app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

KITCHEN_SQL = """
CREATE TABLE kitchen_orders (
    order_id TEXT PRIMARY KEY,
    order_no TEXT NOT NULL,
    terminal_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    status TEXT NOT NULL,
    items_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_kitchen_orders_status ON kitchen_orders (status);
"""

PROVISIONING_RESUME_SQL = """
ALTER TABLE provisioning_runs ADD COLUMN profile_json TEXT;
ALTER TABLE provisioning_runs ADD COLUMN applied_os INTEGER NOT NULL DEFAULT 0;
"""

TAX_INCLUSIVE_HSN_SQL = """
ALTER TABLE products ADD COLUMN hsn_code TEXT NOT NULL DEFAULT '';
ALTER TABLE products ADD COLUMN tax_inclusive INTEGER NOT NULL DEFAULT 0;
"""

TAX_AUDIT_PAYMENTS_SQL = """
ALTER TABLE sales ADD COLUMN igst_paise INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN round_off_paise INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sales ADD COLUMN round_off_applied INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sale_returns ADD COLUMN igst_paise INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sale_returns ADD COLUMN round_off_paise INTEGER NOT NULL DEFAULT 0;
-- manual = 1: the cashier confirmed the payment or refund; no payment terminal knows it.
ALTER TABLE sale_tenders ADD COLUMN manual INTEGER NOT NULL DEFAULT 0;
ALTER TABLE return_tenders ADD COLUMN manual INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cash_movements ADD COLUMN approved_by TEXT;
-- Events from before this version have no hash; the chain starts with the first event that has one.
ALTER TABLE audit_logs ADD COLUMN entry_hash TEXT;
CREATE TABLE received_batches (
    terminal_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (terminal_id, batch_id)
);
UPDATE update_ledger SET status = 'staged', reason = replace(reason, 'Installed ', 'Staged ')
    WHERE status = 'installed';
"""

# Each entry upgrades the database by one version. Never edit a released entry; append a new one.
MIGRATIONS: tuple[str, ...] = (
    SCHEMA_SQL,
    SALES_FEATURES_SQL,
    RETURNS_CASH_STOCK_SQL,
    APP_STATE_SQL,
    KITCHEN_SQL,
    PROVISIONING_RESUME_SQL,
    TAX_INCLUSIVE_HSN_SQL,
    TAX_AUDIT_PAYMENTS_SQL,
)


def _statements(script: str) -> Iterator[str]:
    """Split a SQL script into statements so that a migration can run in one transaction."""
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""


class DatabaseManager:
    """SQLite database manager with WAL durability and versioned schema migrations.

    One connection is shared by all threads. A lock makes each transaction exclusive,
    so transactions must be short and must not be nested.
    """

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self.schema_version = len(MIGRATIONS)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=FULL;")
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def _migrate(self) -> None:
        with self.transaction(immediate=True) as conn:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > self.schema_version:
                raise RuntimeError(
                    f"Database schema {current} is newer than supported schema {self.schema_version}. Update MeridianPOS."
                )
            for script in MIGRATIONS[current:]:
                for statement in _statements(script):
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {self.schema_version}")

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Execute a block inside an explicit SQLite transaction."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;" if immediate else "BEGIN;")
            try:
                yield self._conn
                self._conn.execute("COMMIT;")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK;")
                raise

    def integrity_errors(self) -> list[str]:
        """Return the problems found by PRAGMA integrity_check; an empty list means the database is sound."""
        with self._lock:
            rows = self._conn.execute("PRAGMA integrity_check").fetchall()
        return [row[0] for row in rows if row[0] != "ok"]

    def copy_to(self, target: sqlite3.Connection) -> None:
        """Copy the live database into another connection with the SQLite online backup API."""
        with self._lock:
            self._conn.backup(target)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

"""Stock ledger. Only products with a stock record are tracked."""

from __future__ import annotations

import sqlite3
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..core.security import APPROVERS, DBAuthManager, SessionToken


@dataclass(frozen=True)
class StockItem:
    sku: str
    name: str
    on_hand: int
    low_threshold: int


def move_stock(
    conn: sqlite3.Connection, items: list[dict[str, Any]], sign: int, reason: str, reference_id: str, operator: str
) -> tuple[str, ...]:
    """Move the stock of sold (-1) or returned (+1) line records inside the caller's transaction.

    A combo moves its components. Returns the SKUs that are now at or below their threshold.
    """
    quantities: Counter[str] = Counter()
    for item in items:
        parts = item.get("components") or [{"sku": item["sku"], "quantity": 1}]
        for part in parts:
            quantities[part["sku"]] += part["quantity"] * item["qty"]
    low = []
    for sku, quantity in sorted(quantities.items()):
        row = conn.execute(
            "UPDATE stock_items SET on_hand = on_hand + ? WHERE sku = ? RETURNING on_hand, low_threshold",
            (sign * quantity, sku),
        ).fetchone()
        if row is None:
            continue
        _write_movement(conn, sku, sign * quantity, reason, reference_id, operator)
        if row["on_hand"] <= row["low_threshold"]:
            low.append(sku)
    return tuple(low)


def _write_movement(
    conn: sqlite3.Connection, sku: str, quantity: int, reason: str, reference_id: str, operator: str
) -> None:
    conn.execute(
        "INSERT INTO stock_movements (movement_id, sku, quantity, reason, reference_id, operator, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), sku, quantity, reason, reference_id, operator, datetime.now(timezone.utc).isoformat()),
    )


class InventoryService:
    """Manual stock changes and stock reports."""

    def __init__(self, db: DatabaseManager, auth: DBAuthManager, audit: AuditLogger) -> None:
        self._db = db
        self._auth = auth
        self._audit = audit

    def adjust(self, token: SessionToken, sku: str, change: int, reason: str) -> int:
        """Change the stock of a product, start tracking it if needed, and return the new quantity."""
        self._auth.verify_token(token, required_roles=APPROVERS)
        if change == 0 or not reason.strip():
            raise ValueError("A stock adjustment needs a quantity and a reason.")
        with self._db.transaction(immediate=True) as conn:
            self._track(conn, sku)
            on_hand = conn.execute(
                "UPDATE stock_items SET on_hand = on_hand + ? WHERE sku = ? RETURNING on_hand", (change, sku)
            ).fetchone()[0]
            _write_movement(conn, sku, change, f"adjustment: {reason.strip()}", "", token.username)
        self._audit.record(token.username, "stock_adjusted", f"sku={sku} change={change} on_hand={on_hand}")
        return on_hand

    def set_threshold(self, token: SessionToken, sku: str, low_threshold: int) -> None:
        """Set the quantity at which a product counts as low."""
        self._auth.verify_token(token, required_roles=APPROVERS)
        if low_threshold < 0:
            raise ValueError("The threshold cannot be negative.")
        with self._db.transaction(immediate=True) as conn:
            self._track(conn, sku)
            conn.execute("UPDATE stock_items SET low_threshold = ? WHERE sku = ?", (low_threshold, sku))

    @staticmethod
    def _track(conn: sqlite3.Connection, sku: str) -> None:
        if not conn.execute("SELECT 1 FROM products WHERE sku = ?", (sku,)).fetchone():
            raise ValueError(f"Unknown SKU: {sku}")
        if conn.execute("SELECT 1 FROM combo_meals WHERE combo_sku = ?", (sku,)).fetchone():
            raise ValueError(f"{sku} is a combo. Track its components instead.")
        conn.execute("INSERT OR IGNORE INTO stock_items (sku, on_hand, low_threshold) VALUES (?, 0, 0)", (sku,))

    def list_stock(self, low_only: bool = False) -> list[StockItem]:
        """Return tracked products ordered by SKU."""
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT sku, name, on_hand, low_threshold FROM stock_items JOIN products USING (sku) "
                "WHERE ? = 0 OR on_hand <= low_threshold ORDER BY sku",
                (int(low_only),),
            ).fetchall()
        return [StockItem(*row) for row in rows]

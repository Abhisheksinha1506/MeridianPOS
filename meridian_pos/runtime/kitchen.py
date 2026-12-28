"""Kitchen orders for the kitchen video system (KVS) and the order ready board (ORB)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..core.security import KITCHEN_ROLES, DBAuthManager, SessionToken

NEXT_STATUS = {"queued": "preparing", "preparing": "ready", "ready": "served"}
SCREENS = {"KVS": ("queued", "preparing", "ready"), "ORB": ("preparing", "ready")}


def create_kitchen_order(
    conn: sqlite3.Connection, sale_id: str, invoice_no: str, terminal_id: str, business_date: str, items: list[dict]
) -> None:
    """Queue a sold order for the kitchen inside the sale's transaction."""
    now = datetime.now(timezone.utc).isoformat()
    lines = [
        {
            "name": item["name"],
            "quantity": item["qty"],
            "modifiers": [modifier["name"] for modifier in item["modifiers"]],
            "components": item["components"],
        }
        for item in items
    ]
    conn.execute(
        "INSERT INTO kitchen_orders (order_id, order_no, terminal_id, business_date, status, items_json, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
        (sale_id, invoice_no[-3:], terminal_id, business_date, json.dumps(lines), now, now),
    )


def cancel_kitchen_order(conn: sqlite3.Connection, sale_id: str) -> None:
    """Take a voided sale off the kitchen screens, unless it was already served."""
    conn.execute(
        "UPDATE kitchen_orders SET status = 'cancelled', updated_at = ? WHERE order_id = ? AND status <> 'served'",
        (datetime.now(timezone.utc).isoformat(), sale_id),
    )


class KitchenService:
    """Shows open orders per screen and moves them forward."""

    def __init__(self, db: DatabaseManager, auth: DBAuthManager, audit: AuditLogger) -> None:
        self._db = db
        self._auth = auth
        self._audit = audit

    def orders(self, screen: str) -> list[dict[str, Any]]:
        """Return the open orders for a screen, oldest first."""
        if screen not in SCREENS:
            raise ValueError(f"The screen must be one of: {', '.join(SCREENS)}.")
        statuses = SCREENS[screen]
        marks = ", ".join("?" for _ in statuses)
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT order_id, order_no, status, items_json, created_at FROM kitchen_orders "
                f"WHERE status IN ({marks}) ORDER BY rowid",
                statuses,
            ).fetchall()
        return [
            {
                "order_id": row["order_id"],
                "order_no": row["order_no"],
                "status": row["status"],
                "created_at": row["created_at"],
                "items": json.loads(row["items_json"]),
            }
            for row in rows
        ]

    def bump(self, token: SessionToken, order_id: str, from_status: str) -> str:
        """Move an order to its next status and return that status.

        from_status is the status the user saw. Raises RuntimeError if the order has moved since,
        so that a double press does not skip a step.
        """
        self._auth.verify_token(token, required_roles=KITCHEN_ROLES)
        if from_status not in NEXT_STATUS:
            raise ValueError(f"An order cannot move on from '{from_status}'.")
        status = NEXT_STATUS[from_status]
        with self._db.transaction(immediate=True) as conn:
            moved = conn.execute(
                "UPDATE kitchen_orders SET status = ?, updated_at = ? WHERE order_id = ? AND status = ?",
                (status, datetime.now(timezone.utc).isoformat(), order_id, from_status),
            ).rowcount
        if moved != 1:
            raise RuntimeError("This order was already moved.")
        self._audit.record(token.username, "order_bumped", f"order={order_id} status={status}")
        return status

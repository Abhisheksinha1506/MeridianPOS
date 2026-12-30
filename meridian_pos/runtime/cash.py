"""Cash drawer accountability: movements and expected cash."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..core.security import OPERATORS, DBAuthManager, SessionToken
from ..peripherals.hal import CashDrawer
from .payments import CASH

# Sign of each movement type in the expected drawer amount.
MOVEMENT_SIGNS = {"float_in": 1, "paid_in": 1, "safe_drop": -1, "pickup": -1, "paid_out": -1}


def cash_movement_totals(conn: sqlite3.Connection, shift_id: str) -> dict[str, int]:
    """Return the total of each movement type in a shift."""
    rows = conn.execute(
        "SELECT movement_type, SUM(amount_paise) FROM cash_movements WHERE shift_id = ? GROUP BY movement_type",
        (shift_id,),
    )
    return {row[0]: int(row[1]) for row in rows}


def expected_cash(conn: sqlite3.Connection, shift_id: str) -> int:
    """Return the cash that must be in the drawer: float + cash sales - cash refunds +/- movements."""
    opening, sales, refunds = conn.execute(
        """
        SELECT (SELECT opening_float_paise FROM shifts WHERE shift_id = :shift),
               (SELECT COALESCE(SUM(amount_paise), 0) FROM sale_tenders JOIN sales USING (sale_id)
                WHERE shift_id = :shift AND sales.status = 'committed' AND tender_type = :cash),
               (SELECT COALESCE(SUM(amount_paise), 0) FROM return_tenders JOIN sale_returns USING (return_id)
                WHERE shift_id = :shift AND sale_returns.status = 'committed' AND tender_type = :cash)
        """,
        {"shift": shift_id, "cash": CASH},
    ).fetchone()
    movements = cash_movement_totals(conn, shift_id)
    return opening + sales - refunds + sum(MOVEMENT_SIGNS[kind] * amount for kind, amount in movements.items())


class CashManager:
    """Records cash that enters or leaves the drawer outside sales."""

    def __init__(self, db: DatabaseManager, auth: DBAuthManager, audit: AuditLogger) -> None:
        self._db = db
        self._auth = auth
        self._audit = audit

    def record(
        self,
        token: SessionToken,
        shift,
        movement_type: str,
        amount_paise: int,
        reason: str,
        idempotency_key: str,
        approval: SessionToken | None = None,
    ) -> None:
        """Record one movement in an open shift. Repeating an idempotency_key has no effect.

        Cash that leaves the drawer needs the token of a supervisor or admin in approval, unless the
        operator has such a role.
        Raises ValueError if more cash would leave than the drawer should hold.
        """
        self._auth.verify_token(token, required_roles=OPERATORS)
        if movement_type not in MOVEMENT_SIGNS:
            raise ValueError(f"Cash movement must be one of: {', '.join(MOVEMENT_SIGNS)}.")
        if amount_paise < 1:
            raise ValueError("The amount must be at least 1 paisa.")
        if not reason.strip():
            raise ValueError("A reason is required.")
        approved_by = None
        if MOVEMENT_SIGNS[movement_type] < 0:
            approved_by = self._auth.require_approver(token, approval, "Taking cash out")
        with self._db.transaction(immediate=True) as conn:
            if conn.execute("SELECT 1 FROM cash_movements WHERE idempotency_key = ?", (idempotency_key,)).fetchone():
                return
            if not conn.execute(
                "SELECT 1 FROM shifts WHERE shift_id = ? AND status = 'open'", (shift.shift_id,)
            ).fetchone():
                raise ValueError("The shift is not open.")
            if MOVEMENT_SIGNS[movement_type] < 0 and amount_paise > expected_cash(conn, shift.shift_id):
                raise ValueError("The drawer does not hold that much cash.")
            conn.execute(
                "INSERT INTO cash_movements (movement_id, idempotency_key, shift_id, movement_type, amount_paise, "
                "reason, operator, approved_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(uuid.uuid4()),
                    idempotency_key,
                    shift.shift_id,
                    movement_type,
                    amount_paise,
                    reason.strip(),
                    token.username,
                    approved_by,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        self._audit.record(
            token.username,
            "cash_movement",
            f"{movement_type} {amount_paise} shift={shift.shift_id} approved_by={approved_by}",
        )

    def open_drawer_manual(
        self, token: SessionToken, drawer: CashDrawer, reason: str, approval: SessionToken | None = None
    ) -> str:
        """Open the cash drawer outside a sale with supervisor/admin approval and an audit record."""
        self._auth.verify_token(token, required_roles=OPERATORS)
        if not reason.strip():
            raise ValueError("A reason is required to open the cash drawer manually.")
        approver = self._auth.require_approver(token, approval, "Manual cash drawer open")
        drawer.open()
        self._audit.record(token.username, "manual_drawer_open", f"reason={reason.strip()} approved_by={approver}")
        return approver

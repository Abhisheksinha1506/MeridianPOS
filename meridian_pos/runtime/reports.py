"""Read-only shift report (X-report)."""

from __future__ import annotations

from typing import Any

from ..core.database import DatabaseManager
from ..peripherals.sales_totals import collect_totals
from .cash import cash_movement_totals, expected_cash


def x_report(db: DatabaseManager, shift_id: str) -> dict[str, Any]:
    """Return the current totals of a shift without changing the shift or the business date.

    The report shows the expected cash, so do not show it to a cashier before the count.
    """
    with db.transaction() as conn:
        shift = conn.execute(
            "SELECT terminal_id, operator, business_date, status, opening_float_paise FROM shifts WHERE shift_id = ?",
            (shift_id,),
        ).fetchone()
        if not shift:
            raise ValueError(f"Unknown shift: {shift_id}")
        totals = collect_totals(conn, shift_id=shift_id)
        movements = cash_movement_totals(conn, shift_id)
        cash = expected_cash(conn, shift_id)
    kinds = sorted({*totals.sales.tenders, *totals.returns.tenders})
    return {
        "shift_id": shift_id,
        **dict(shift),
        "sales": {
            "count": totals.sales.count,
            "total_paise": totals.sales.total_cents,
            "tax_paise": totals.sales.tax_cents,
            "discount_paise": totals.discount_cents,
            "round_off_paise": totals.sales.round_off_cents,
        },
        "returns": {
            "return_count": totals.returns.count - totals.void_count,
            "void_count": totals.void_count,
            "total_paise": totals.returns.total_cents,
            "tax_paise": totals.returns.tax_cents,
            "round_off_paise": totals.returns.round_off_cents,
        },
        "net": {"total_paise": totals.net_cents, "tax_paise": totals.net_tax_cents},
        "tenders": {
            kind: {
                "sales_paise": totals.sales.tenders.get(kind, 0),
                "refund_paise": totals.returns.tenders.get(kind, 0),
                "net_paise": totals.sales.tenders.get(kind, 0) - totals.returns.tenders.get(kind, 0),
            }
            for kind in kinds
        },
        "tax_buckets": [vars(bucket) for bucket in totals.sales.tax_buckets],
        "cash_movements": movements,
        "expected_cash_paise": cash,
    }

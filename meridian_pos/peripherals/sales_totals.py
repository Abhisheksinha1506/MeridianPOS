"""Sales, return, tender, and GST totals shared by X-reports and Z-reports."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TaxBucket:
    """Total for one GST rate in basis points (500 = 5%)."""

    rate_bps: int
    base_cents: int
    cgst_cents: int
    sgst_cents: int
    igst_cents: int = 0

    @property
    def tax_cents(self) -> int:
        return self.cgst_cents + self.sgst_cents + self.igst_cents


@dataclass(frozen=True)
class DocumentTotals:
    """Totals of a set of invoices or credit notes. Amounts are in minor units (paise)."""

    count: int
    total_cents: int
    tax_cents: int
    tax_buckets: list[TaxBucket] = field(default_factory=list)
    tenders: dict[str, int] = field(default_factory=dict)
    round_off_cents: int = 0


@dataclass(frozen=True)
class SalesTotals:
    sales: DocumentTotals
    returns: DocumentTotals
    void_count: int
    discount_cents: int

    @property
    def net_cents(self) -> int:
        return self.sales.total_cents - self.returns.total_cents

    @property
    def net_tax_cents(self) -> int:
        return self.sales.tax_cents - self.returns.tax_cents


def _document_totals(rows: list[sqlite3.Row], tenders: list[sqlite3.Row], label: str) -> DocumentTotals:
    by_rate: dict[int, list[int]] = {}
    for row in rows:
        for item in json.loads(row["items_json"]):
            totals = by_rate.setdefault(item["gst_rate_bps"], [0, 0, 0, 0])
            totals[0] += item["subtotal_paise"]
            totals[1] += item["cgst_paise"]
            totals[2] += item["sgst_paise"]
            totals[3] += item.get("igst_paise", 0)
    buckets = [TaxBucket(rate, *totals) for rate, totals in sorted(by_rate.items())]

    total = sum(row["total_paise"] for row in rows)
    header = (
        sum(row["subtotal_paise"] for row in rows),
        sum(row["cgst_paise"] for row in rows),
        sum(row["sgst_paise"] for row in rows),
        sum(row["igst_paise"] for row in rows),
    )
    lines = (
        sum(b.base_cents for b in buckets),
        sum(b.cgst_cents for b in buckets),
        sum(b.sgst_cents for b in buckets),
        sum(b.igst_cents for b in buckets),
    )
    by_tender = {row["tender_type"]: int(row["amount"]) for row in tenders}
    round_off = sum(row["round_off_paise"] for row in rows)
    if lines != header or sum(header) + round_off != total or sum(by_tender.values()) != total:
        raise ValueError(f"Items or tenders do not match the {label} totals.")
    return DocumentTotals(len(rows), total, sum(header[1:]), buckets, by_tender, round_off)


def collect_totals(conn: sqlite3.Connection, **scope: str) -> SalesTotals:
    """Total the committed sales and returns that match every column in scope, such as shift_id.

    Raises ValueError if line items or tenders do not add up to the stored totals.
    """
    where = " AND ".join(f"{column} = :{column}" for column in scope)
    documents = {}
    for table, key, tender_table in (("sales", "sale_id", "sale_tenders"), ("sale_returns", "return_id", "return_tenders")):
        rows = conn.execute(f"SELECT * FROM {table} WHERE {where} AND status = 'committed'", scope).fetchall()
        tenders = conn.execute(
            f"SELECT tender_type, SUM(amount_paise) AS amount FROM {tender_table} WHERE {key} IN "
            f"(SELECT {key} FROM {table} WHERE {where} AND status = 'committed') GROUP BY tender_type ORDER BY tender_type",
            scope,
        ).fetchall()
        documents[table] = (rows, tenders)
    sales, returns = documents["sales"][0], documents["sale_returns"][0]
    return SalesTotals(
        sales=_document_totals(*documents["sales"], "sale"),
        returns=_document_totals(*documents["sale_returns"], "return"),
        void_count=sum(row["kind"] == "void" for row in returns),
        discount_cents=sum(row["discount_paise"] for row in sales),
    )

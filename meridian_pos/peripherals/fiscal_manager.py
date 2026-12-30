"""Fiscal Manager for GST Z-reports, SOD/EOD, and firmware update state.

Fields named *_cents hold minor currency units (paise for INR).
"""

from __future__ import annotations

import sqlite3
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..transfer.client import enqueue_batch
from .hal import FiscalDevice, PeripheralError, PeripheralErrorCode
from .sales_totals import SalesTotals, TaxBucket, collect_totals

ID_FIELDS = ("StoreId", "TerminalId", "BusinessDate")
LIST_FIELDS = ("Tenders", "TaxBuckets", "ReturnTaxBuckets")


def z_report_as_dict(xml_payload: str) -> dict[str, Any]:
    """Convert a stored Z-report to JSON-ready data with whole numbers for counts and amounts."""

    def value(text: str | None) -> int | str:
        text = text or ""
        return int(text) if text.lstrip("-").isdigit() else text

    detail = ET.fromstring(xml_payload).find("ZDetail")
    report: dict[str, Any] = {}
    for element in detail if detail is not None else ():
        if element.tag in ID_FIELDS:
            report[element.tag] = element.text or ""
        elif element.tag in LIST_FIELDS:
            report[element.tag] = [{k: value(v) for k, v in child.attrib.items()} for child in element]
        else:
            report[element.tag] = value(element.text)
    return report


class FiscalManager(FiscalDevice):
    """Manages Start-of-Day, End-of-Day Z-report persistence, and FCU firmware updates."""

    def __init__(self, db: DatabaseManager, audit: AuditLogger, config: StoreConfig, state_dir: Path) -> None:
        self._db = db
        self._audit = audit
        self._config = config
        self._state_dir = state_dir
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._busy_updating = False

    def start_of_day(self, business_date: str) -> None:
        """Mark Start-of-Day completed and record SOD marker file."""
        if self._busy_updating:
            raise PeripheralError(PeripheralErrorCode.FISCAL_MODE, "Fiscal unit is updating firmware.")
        marker = self._state_dir / "last_sod.txt"
        marker.write_text(
            f"SOD_COMPLETED business_date={business_date} ts={datetime.now(timezone.utc).isoformat()}\n",
            encoding="utf-8",
        )
        self._audit.record("fiscal", "sod", f"Start-of-Day completed for {business_date}")

    def end_of_day(self, business_date: str) -> str:
        """Close the business date and return its Z-report built from committed register sales.

        A date that already has a Z-report returns the stored report unchanged.
        Raises PeripheralError if a shift is open, no shift exists for the date,
        or the sale items do not add up to the sale totals.
        """
        if self._busy_updating:
            raise PeripheralError(PeripheralErrorCode.FISCAL_MODE, "Fiscal unit is updating firmware.")
        business_date = date.fromisoformat(business_date).isoformat()
        terminal_id = self._config.terminal_id

        with self._db.transaction(immediate=True) as conn:
            stored = conn.execute(
                "SELECT xml_payload FROM fiscal_z_reports WHERE terminal_id = ? AND business_date = ?",
                (terminal_id, business_date),
            ).fetchone()
            if stored:
                return stored["xml_payload"]

            self._require_closed_shifts(conn, business_date)
            try:
                totals = collect_totals(conn, terminal_id=terminal_id, business_date=business_date)
            except ValueError as exc:
                raise PeripheralError(PeripheralErrorCode.WRONG_STATE, f"{exc} Date: {business_date}.") from exc
            row = conn.execute(
                "SELECT COALESCE(MAX(cumulative_gross_cents), 0) AS cg, COALESCE(MAX(cumulative_tax_cents), 0) AS ct, "
                "(SELECT COALESCE(SUM(total_paise), 0) FROM sale_returns WHERE terminal_id = :terminal "
                "AND status = 'committed' AND business_date IN (SELECT business_date FROM fiscal_z_reports "
                "WHERE terminal_id = :terminal UNION SELECT :date)) AS returned "
                "FROM fiscal_z_reports WHERE terminal_id = :terminal",
                {"terminal": terminal_id, "date": business_date},
            ).fetchone()
            cum_gross = int(row["cg"]) + totals.sales.total_cents
            cum_tax = int(row["ct"]) + totals.sales.tax_cents
            xml_payload = self._render_z_xml(business_date, totals, cum_gross, cum_tax, cum_gross - int(row["returned"]))
            conn.execute(
                """
                INSERT INTO fiscal_z_reports
                (store_id, terminal_id, business_date, receipt_count, void_count, gross_cents, tax_cents,
                 cumulative_gross_cents, cumulative_tax_cents, xml_payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._config.store_id,
                    terminal_id,
                    business_date,
                    totals.sales.count,
                    totals.void_count,
                    totals.sales.total_cents,
                    totals.sales.tax_cents,
                    cum_gross,
                    cum_tax,
                    xml_payload,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            enqueue_batch(
                conn,
                terminal_id,
                f"z-{terminal_id}-{business_date}",
                {"type": "z_report", "report": z_report_as_dict(xml_payload)},
            )

        self._audit.record("fiscal", "eod", f"Emitted Z-report for {business_date} gross={totals.sales.total_cents}")
        return xml_payload

    def run_firmware_update(self, firmware_bytes: bytes) -> bool:
        """Simulate FCU firmware update lifecycle with busy-lock and control markers."""
        self._busy_updating = True
        success_flag = self._state_dir / "fcu_update.success"
        error_flag = self._state_dir / "fcu_update.error"
        for p in (success_flag, error_flag):
            if p.exists():
                p.unlink()
        try:
            if not firmware_bytes:
                error_flag.write_text("Empty firmware payload", encoding="utf-8")
                self._audit.record("fiscal", "fcu_update", "Firmware update failed: empty payload", level="ERROR")
                return False
            success_flag.write_text(f"Updated {len(firmware_bytes)} bytes", encoding="utf-8")
            self._audit.record("fiscal", "fcu_update", f"Firmware update succeeded ({len(firmware_bytes)} bytes)")
            return True
        finally:
            self._busy_updating = False

    def _require_closed_shifts(self, conn: sqlite3.Connection, business_date: str) -> None:
        statuses = {
            row["status"]
            for row in conn.execute(
                "SELECT DISTINCT status FROM shifts WHERE terminal_id = ? AND business_date = ?",
                (self._config.terminal_id, business_date),
            )
        }
        if not statuses:
            raise PeripheralError(PeripheralErrorCode.WRONG_STATE, f"No shift exists for {business_date}.")
        if "open" in statuses:
            raise PeripheralError(
                PeripheralErrorCode.WRONG_STATE, f"Close the open shift for {business_date} before End-of-Day."
            )

    def _render_z_xml(
        self, business_date: str, totals: SalesTotals, cum_gross: int, cum_tax: int, cum_net: int
    ) -> str:
        sales, returns = totals.sales, totals.returns
        named_tenders = {"CashCents": "cash", "CardCents": "card", "MealVoucherCents": "meal_voucher", "UpiCents": "upi"}
        other = sum(amount for kind, amount in sales.tenders.items() if kind not in named_tenders.values())
        root = ET.Element("FiscalZReport")
        detail = ET.SubElement(root, "ZDetail")
        fields = {
            "StoreId": self._config.store_id,
            "TerminalId": self._config.terminal_id,
            "BusinessDate": business_date,
            "ReceiptCount": sales.count,
            "ReturnCount": returns.count - totals.void_count,
            "VoidCount": totals.void_count,
            "GrossCents": sales.total_cents,
            "TaxCents": sales.tax_cents,
            "DiscountCents": totals.discount_cents,
            "RoundOffCents": sales.round_off_cents,
            "ReturnCents": returns.total_cents,
            "ReturnTaxCents": returns.tax_cents,
            "ReturnRoundOffCents": returns.round_off_cents,
            "NetCents": totals.net_cents,
            "NetTaxCents": totals.net_tax_cents,
            **{tag: sales.tenders.get(kind, 0) for tag, kind in named_tenders.items()},
            "OtherCents": other,
            "CumulativeGrossCents": cum_gross,
            "CumulativeTaxCents": cum_tax,
            "CumulativeNetCents": cum_net,
        }
        for tag, val in fields.items():
            ET.SubElement(detail, tag).text = str(val)
        tenders_el = ET.SubElement(detail, "Tenders")
        for kind in sorted({*sales.tenders, *returns.tenders}):
            sold, refunded = sales.tenders.get(kind, 0), returns.tenders.get(kind, 0)
            ET.SubElement(
                tenders_el,
                "Tender",
                type=kind,
                sales_cents=str(sold),
                refund_cents=str(refunded),
                net_cents=str(sold - refunded),
            )
        self._render_buckets(detail, "TaxBuckets", sales.tax_buckets)
        self._render_buckets(detail, "ReturnTaxBuckets", returns.tax_buckets)
        return ET.tostring(root, encoding="unicode")

    @staticmethod
    def _render_buckets(parent: ET.Element, tag: str, buckets: list[TaxBucket]) -> None:
        element = ET.SubElement(parent, tag)
        for b in buckets:
            ET.SubElement(
                element,
                "Bucket",
                rate_bps=str(b.rate_bps),
                base_cents=str(b.base_cents),
                cgst_cents=str(b.cgst_cents),
                sgst_cents=str(b.sgst_cents),
                igst_cents=str(b.igst_cents),
                tax_cents=str(b.tax_cents),
            )

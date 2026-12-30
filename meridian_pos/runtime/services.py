"""Shared construction of the register services used by the CLI console and the web console."""

from __future__ import annotations

from dataclasses import dataclass

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.localization import LocalizationService, StoreLocalization
from ..core.logging_audit import AuditLogger
from ..core.security import DBAuthManager
from ..peripherals.escpos import (
    DeviceFileEscPosTransport,
    EscPosCashDrawer,
    EscPosReceiptPrinter,
    TcpEscPosTransport,
)
from ..peripherals.hal import CashDrawer, PaymentTerminal, ReceiptPrinter, TcpTransportConfig
from ..peripherals.payment_driver import ManualPaymentTerminal, SimulatedPaymentTerminal, build_upi_qr_uri
from ..peripherals.qr import encode_qr
from ..peripherals.simulated_devices import SimulatedCashDrawer, SimulatedReceiptPrinter
from .cash import CashManager
from .catalog import CatalogRepository
from .inventory import InventoryService
from .kitchen import KitchenService
from .payments import UPI_ID_MISSING
from .register import SaleService, ShiftManager
from .returns import ReturnService


@dataclass(frozen=True)
class RegisterServices:
    """Everything one terminal needs to sell, sharing one database and one set of devices."""

    db: DatabaseManager
    config: StoreConfig
    audit: AuditLogger
    auth: DBAuthManager
    localization: LocalizationService
    catalog: CatalogRepository
    shifts: ShiftManager
    sales: SaleService
    returns: ReturnService
    cash: CashManager
    inventory: InventoryService
    kitchen: KitchenService
    drawer: CashDrawer
    printer: ReceiptPrinter
    payment_terminal: PaymentTerminal


def _build_printer_and_drawer(config: StoreConfig) -> tuple[ReceiptPrinter, CashDrawer]:
    if config.printer_mode == "tcp":
        transport = TcpEscPosTransport(TcpTransportConfig(config.printer_host, config.printer_port))
        return EscPosReceiptPrinter(transport, paper_mm=config.printer_paper_mm), EscPosCashDrawer(transport)
    if config.printer_mode == "device_file":
        transport = DeviceFileEscPosTransport(config.printer_device)
        return EscPosReceiptPrinter(transport, paper_mm=config.printer_paper_mm), EscPosCashDrawer(transport)
    return SimulatedReceiptPrinter(), SimulatedCashDrawer()


MAX_UPI_URI_LENGTH = 400


def upi_payment_rows(localization: StoreLocalization, amount_paise: int, reference: str) -> list[str]:
    """Return the QR code that asks a UPI app to pay this amount to the store.

    Raises ValueError if the store has no UPI ID.
    """
    if not localization.upi_id:
        raise ValueError(UPI_ID_MISSING)
    name = localization.fields.get("business_name", "")
    uri = build_upi_qr_uri(localization.upi_id, name, amount_paise, reference)
    while len(uri) > MAX_UPI_URI_LENGTH and name:  # A shorter name keeps the code easy to scan.
        name = name[:-1]
        uri = build_upi_qr_uri(localization.upi_id, name, amount_paise, reference)
    return encode_qr(uri)


def build_services(
    db: DatabaseManager,
    config: StoreConfig,
    secret_key: bytes,
    payment_terminal: PaymentTerminal | None = None,
) -> RegisterServices:
    """Build the services for the configured terminal. payment_terminal replaces the one from the config."""
    audit = AuditLogger(db)
    auth = DBAuthManager(db, secret_key=secret_key)
    localization = LocalizationService(db, config.resolved_country, config.default_country_fields)
    printer, drawer = _build_printer_and_drawer(config)
    if payment_terminal is None:
        payment_terminal = SimulatedPaymentTerminal() if config.payment_mode == "simulated" else ManualPaymentTerminal()
    return RegisterServices(
        db=db,
        config=config,
        audit=audit,
        auth=auth,
        localization=localization,
        catalog=CatalogRepository(db),
        shifts=ShiftManager(db, auth, audit, config, localization),
        sales=SaleService(db, auth, audit, config, drawer, printer, payment_terminal, localization),
        returns=ReturnService(db, auth, audit, config, drawer, printer, payment_terminal, localization),
        cash=CashManager(db, auth, audit),
        inventory=InventoryService(db, auth, audit),
        kitchen=KitchenService(db, auth, audit),
        drawer=drawer,
        printer=printer,
        payment_terminal=payment_terminal,
    )

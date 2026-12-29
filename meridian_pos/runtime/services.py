"""Shared construction of the register services used by the CLI console and the web console."""

from __future__ import annotations

from dataclasses import dataclass

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.localization import LocalizationService
from ..core.logging_audit import AuditLogger
from ..core.security import DBAuthManager
from ..peripherals.escpos import (
    DeviceFileEscPosTransport,
    EscPosCashDrawer,
    EscPosReceiptPrinter,
    TcpEscPosTransport,
)
from ..peripherals.hal import CashDrawer, PaymentTerminal, ReceiptPrinter, TcpTransportConfig
from ..peripherals.payment_driver import SimulatedPaymentTerminal
from ..peripherals.simulated_devices import SimulatedCashDrawer, SimulatedReceiptPrinter
from .cash import CashManager
from .catalog import CatalogRepository
from .inventory import InventoryService
from .kitchen import KitchenService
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


def build_services(
    db: DatabaseManager,
    config: StoreConfig,
    secret_key: bytes,
    payment_terminal: PaymentTerminal | None = None,
) -> RegisterServices:
    """Build the services for the configured terminal. Devices are simulated unless one is given."""
    audit = AuditLogger(db)
    auth = DBAuthManager(db, secret_key=secret_key)
    localization = LocalizationService(db, config.resolved_country, config.default_country_fields)
    printer, drawer = _build_printer_and_drawer(config)
    payment_terminal = payment_terminal or SimulatedPaymentTerminal()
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

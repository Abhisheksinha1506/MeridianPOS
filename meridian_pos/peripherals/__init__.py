"""Hardware Abstraction Layer (HAL), Fiscal Manager, and Payment Driver."""

from .fiscal_manager import FiscalManager, z_report_as_dict
from .hal import (
    BarcodeScanner,
    CashDrawer,
    CustomerDisplay,
    FiscalDevice,
    PaymentTerminal,
    PeripheralError,
    PeripheralErrorCode,
    ReceiptPrinter,
    SerialTransportConfig,
    TcpTransportConfig,
)
from .sales_totals import TaxBucket
from .simulated_devices import SimulatedBarcodeScanner, SimulatedCashDrawer, SimulatedReceiptPrinter
from .payment_driver import (
    PaymentRequest,
    PaymentResponse,
    PaymentTransactionType,
    SimulatedPaymentTerminal,
)

__all__ = [
    "BarcodeScanner",
    "CashDrawer",
    "CustomerDisplay",
    "FiscalDevice",
    "FiscalManager",
    "PaymentRequest",
    "PaymentResponse",
    "PaymentTerminal",
    "PaymentTransactionType",
    "PeripheralError",
    "PeripheralErrorCode",
    "ReceiptPrinter",
    "SerialTransportConfig",
    "SimulatedBarcodeScanner",
    "SimulatedCashDrawer",
    "SimulatedPaymentTerminal",
    "SimulatedReceiptPrinter",
    "TaxBucket",
    "TcpTransportConfig",
    "z_report_as_dict",
]

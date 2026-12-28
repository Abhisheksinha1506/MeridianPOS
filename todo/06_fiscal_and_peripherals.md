# TODO 06: Fiscalization & Peripheral Hardware Abstraction

**Reference Counterpart:** `Large_dump/FisManTR/` (`SOD.bat`, `eod.bat`, `KZR/`) + `Large_dump/OKCDriver/` (`devices.xml`, `Errors.xml`, `eftpos.cfg`)

## Current Status
- `hal.py` defines `CashDrawer`, `ReceiptPrinter`, `FiscalDevice`, `PaymentTerminal`, `CustomerDisplay`, and `PeripheralErrorCode`.
- `SimulatedCashDrawer`, `SimulatedReceiptPrinter`, `SimulatedPaymentTerminal`, and `FiscalManager` (SOD, EOD Z-report XML, FCU update simulation) are implemented and tested.

## Remaining Tasks
- [x] **India GST X-Report & Z-Report (Phase 3):**
  - Add read-only `x_report(shift_id)` without closing the shift/day.
  - Extend `FiscalManager.end_of_day()` to emit GST rate-bucket breakdowns (`CGST` + `SGST` per rate slab) in both JSON and XML.
- [x] **Simulated Barcode Scanner:** Add `BarcodeScanner` ABC in `hal.py` and `SimulatedBarcodeScanner` for item lookup.
- [ ] **Vendor SDK Adapters (Blocked Until Vendor Docs Supplied):**
  - ESC/POS thermal printer adapter (USB/Serial/Ethernet).
  - Cash drawer kick adapter.
  - Physical EFT-POS / payment terminal SDK adapter (never storing PAN/CVV/PIN).

## Acceptance Criteria
1. X-Report matches live shift totals without mutating shift state.
2. Vendor adapters drop cleanly behind existing HAL ABCs with zero changes to `SaleService`.

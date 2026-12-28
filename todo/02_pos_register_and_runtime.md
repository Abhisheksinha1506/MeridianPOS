# TODO 02: POS Register, Cart, Tenders, Voids, Cash & Inventory

**Reference Counterpart:** `Large_dump/Newpos61/` (`npApp.exe`, `np6-app.jar`, `POSdata/`)

## Current Status (Phase 1 Complete)
- `CatalogRepository`, `Cart` (India intra-state `CGST` + `SGST` in integer paise), `ShiftManager`, `SaleService` (crash-safe `idempotency_key`, sequential per-FY invoice numbers), and `sale-demo` CLI are implemented and tested.

## Remaining Tasks
- [x] **Interactive Cashier CLI REPL:** Build an interactive terminal session (`login`, `open-shift`, `add <sku> <qty>`, `remove <sku>`, `cart`, `pay-cash <paise>`, `close-shift`).
- [x] **QSR Modifiers & Combos (Phase 2):** Add `product_modifiers` and `combo_meals` tables so QSR items support customizations and bundle pricing.
- [x] **Discounts & Promotions (Phase 2):** Support item-level and order-level discounts (fixed paise or basis-point percentage) with pre-tax GST recalculation.
- [x] **Split Tenders (Phase 2):** Support `sale_tenders` table allowing cash + simulated card + simulated UPI + meal voucher in one order.
- [x] **Supervisor-Gated Voids & Returns (Phase 2):**
  - Line-item void before tender.
  - Post-sale void & full/partial return referencing original `invoice_no`, requiring `Role.SUPERVISOR` or `Role.ADMIN` token.
- [x] **Cash Management (Phase 3):** Add `cash_movements` table (`float_in`, `safe_drop`, `pickup`, `paid_in`, `paid_out`), blind till count at `close_shift`, and expected-vs-counted variance reporting.
- [x] **Inventory Tracking (Phase 3):** Add `stock_items` and `stock_movements` tables; deduct on committed sale, restock on void/return, and emit low-stock alerts.

## Acceptance Criteria
1. All money math uses integer paise or `Decimal` (zero floats).
2. Supervisor RBAC blocks cashier-only voids/returns.
3. Blind shift close reports exact over/short cash variance.

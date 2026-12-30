# MeridianPOS — Complete POS System Roadmap

This roadmap defines the phased plan to evolve **MeridianPOS** from its current foundational prototype into a complete, crash-safe, secure point-of-sale platform.

> **Target Profile (Confirmed):**
> - **Business Type:** Quick-Service Restaurant (QSR)
> - **Country & Tax:** India GST, intra-state (`CGST` + `SGST`) by default, tax-exclusive or tax-inclusive prices, configurable rates per item (sample rates marked as placeholders)
> - **Target Deployment:** Linux, 1 store, 1 till, CLI first (web UI in a later phase), all hardware simulated, synthetic data/credentials only
> - **Network Security Policy:** All network services bind to `127.0.0.1` by default and **refuse other addresses without TLS**. All API routes need a login, and IDC also needs a key per terminal.
> - **Invoice Numbering:** Unique, sequential per Indian Financial Year (`April 1 – March 31`, e.g., `FY26-27/000001`), persisted in SQLite to survive restarts.
> - **Hardware & Data Policy:** Payment and fiscal hardware remain behind HAL interfaces until vendor SDK documentation is supplied. Never store full card numbers, CVVs, or PINs. All monetary values use integer minor units (paise) or `Decimal`—never floats.

---

## Capability Coverage Matrix

| Area | Current State | Status |
| :--- | :--- | :--- |
| **Users & Roles** | Users in SQLite with PBKDF2 hashes, signed tokens, and role checks in the CLI and on HTTP | Done |
| **Shifts** | Open, counted close, one open shift per terminal, date lock after the Z-report | Done |
| **Catalog & Pricing** | Products, modifiers, combos, line and order discounts; CSV menu check, JSON import or signed sync | Done. Not built: categories, price lists |
| **Tax** | CGST + SGST or IGST (store setting), tax-exclusive and tax-inclusive prices, optional rounding to ₹1, rate per item, integer paise | Done. Not built: IGST per customer |
| **Cart** | Add, change, and remove items in the console and on the web | Done |
| **Tenders** | Cash with change; UPI QR code, card, and meal voucher confirmed by staff with a reference; split payment; two-step refunds | Done. Not built: automatic confirmation by a payment provider |
| **Receipts** | Tax invoice, credit note, reprint, ESC/POS 58 mm and 80 mm | Done. GSTIN and HSN/SAC fields to be confirmed |
| **Voids & Returns** | Void and full or partial return with supervisor approval and credit notes | Done |
| **Cash Management** | Float in, drops, pickups, paid in and out, supervisor approval for cash out, blind count, variance | Done |
| **Inventory** | Stock ledger, sale deduction, return restock, low-stock warning | Done. Not built: valuation |
| **Reporting** | X-report; Z-report in XML and JSON with returns, tenders, and GST buckets | Done. Not built: cashier performance |
| **Offline Operation** | Local SQLite with WAL, idempotency keys, crash recovery | Done |
| **Kitchen & Web** | Kitchen and ready screens, cashier and manager web console | Done |
| **Sync** | Signed catalog and config pull; IDC push with TLS, HMAC, and backoff; `idc-receive` saves batches to disk | Done. Not built: service installer for the receiver |
| **Updates** | Signed manifests, staging with rollback, jittered poller, reboot deferral | Done. Staging only |
| **Provisioning** | POS, KVS, ORB, and CSO profiles; guarded OS changes; resume after reboot | Tested with a simulated command runner only |
| **Touch and kiosk** | Touch-to-display mapping, 3-point calibration, kiosk page options, `display` login | Not yet tried on a real touch panel |
| **Multi-device setup** | Production config example; CA, TLS certificate, and IDC key helper | Done; KVS and ORB do not report their status yet |
| **Backup** | Verified online backup, retention, restore with a safety copy, recovery drill | Done |
| **Deployment** | Installer, systemd units, Docker image with a test stage | Done; checked in Linux containers (arm64), not yet on a real machine |
| **Hardware** | ESC/POS printers and cash drawers over TCP or a device file; interfaces for the rest | Not yet tried on a real printer. Card terminals and fiscal printers wait for vendor documentation |

---

## Phased Implementation Plan

### Phase 1: Core Single-Till Sale & Shift Lifecycle (MVP)
**Scope:** One complete, crash-safe cash sale end-to-end.
- **Users & Roles:** Persist users, salted PBKDF2 password hashes, and roles (`cashier`, `supervisor`, `technician`, `admin`) in SQLite (`users` table). Authenticate operator login before opening a shift or ringing sales.
- **Shifts:** `ShiftManager` (`open_shift`, `close_shift`, active-shift guard per terminal, opening float in minor units).
- **Catalog & Pricing:** Minimal `products` table (`sku`, `name`, `unit_price_minor`, `tax_rate_bps`, `active`).
- **Cart & Tax:** Stateful `Cart` / `SaleSession` (add item, update qty, remove item, compute integer/Decimal subtotal, tax, and total).
- **Tenders & Receipts:** Cash tender with amount tendered, change due, simulated `CashDrawer.open()`, and simulated `ReceiptPrinter` output persisted to `receipts` table.
- **Crash Safety & Offline:** SQLite `WAL` mode + `idempotency_key` on orders/payments + atomic transaction committing order, payment, receipt, and shift totals together so a crash mid-sale never loses or duplicates a committed sale.
- **Reporting:** Shift close summary and day's total (`Gross`, `Tax`, `Net`, `Cash Expected`).

**Acceptance Criteria:**
1. Operator logs in with valid credentials; unauthenticated sale attempts fail.
2. Operator opens a shift with an integer opening float; second concurrent open shift on the same terminal is rejected.
3. Items are added to a cart, tax is calculated without floats, cash is tendered, change is computed, and a simulated receipt is generated and stored.
4. Replaying the same `idempotency_key` after a simulated crash returns the existing committed sale without duplicating totals.
5. Closing the shift outputs the shift summary and the day's total matches all committed sales.
6. Automated tests cover every path and pass.

---

### Phase 2: Full Retail/QSR Cart, Multi-Tender, Voids & Returns
**Scope:** Complete register operations, supervisor controls, and simulated non-cash tenders.
- **Catalog & Pricing:** Categories, modifiers/combos, price lists, item-level and order-level discounts (percent & fixed minor units).
- **Tax:** Pluggable tax engine supporting inclusive/exclusive and multi-component taxes (e.g., CGST+SGST or Turkish KDV buckets).
- **Tenders:** Split tenders (e.g., partial cash + simulated card/voucher), overpayment/change rules, masked-only card metadata (last 4 digits + auth code; never PAN/CVV/PIN).
- **Voids & Returns:** Line-item void before tender, post-sale void, and full/partial return against an original receipt, gated by `Supervisor` / `Admin` RBAC approval and logged to `audit_logs`.
- **Receipts:** Receipt reprint, void/return receipt formatting, sequential receipt numbering.

**Acceptance Criteria:**
1. Split-tender sale settles when sum of tenders >= total and rejects underpayment.
2. Line void and post-sale return require `Supervisor`+ token; cashier-only token is rejected.
3. Returns decrement net sales and tax totals accurately and reference the original receipt.
4. Automated tests verify RBAC enforcement, split tenders, tax rounding, and return accounting.

---

### Phase 3: Cash Management, Inventory & Operational Reporting
**Scope:** Back-office till accountability, stock tracking, and management reports.
- **Cash Management:** Till events (`float_in`, `safe_drop`, `pickup`, `paid_in`, `paid_out`), blind till count at shift close, expected-vs-counted cash variance calculation.
- **Inventory:** `stock_items` and `stock_movements` tables; automatic deduction on sale, restock on return, manual adjustment with reason code, low-stock threshold alerts.
- **Reporting:** X-Report (mid-shift snapshot without closing), Z-Report (end-of-day fiscal close), tax-rate breakdown, tender breakdown, cashier performance, and inventory valuation.

**Acceptance Criteria:**
1. Safe drops and paid-outs adjust expected cash-in-drawer accurately; blind close computes exact over/short variance.
2. Completing a sale decrements stock; voiding/returning restores stock.
3. X-Report does not reset shift counters; Z-Report closes the business day and persists immutable XML/JSON output.

---

### Phase 4: Security Hardening, Sync, Backup & Deployment
**Scope:** Production-grade network security, multi-store sync, disaster recovery, and packaging.
- **Network Auth & Encryption:**
  - `WayStationServer`: Add optional/required TLS (`ssl.SSLContext`) and Bearer `SessionToken` + RBAC checks on all `/api/*` endpoints.
  - `IDCTransferClient` / `IDCTargetServer`: Add TLS wrapping and HMAC-SHA256 message authentication with terminal credentials.
  - `BootSynchronizer`: Add signed manifest verification (SHA-256) before applying synced configs.
- **Offline & Sync:** Bi-directional sync (pull catalog/price updates from BO; push orders, shifts, Z-reports, and IDC telemetry when online with exponential backoff).
- **Backup & Recovery:** Automated SQLite online backup (`sqlite3.Connection.backup()`), configurable retention, and startup integrity check (`PRAGMA integrity_check`).
- **Deployment:** Hardened `Dockerfile`, `systemd` unit, environment-driven secrets, and `/health` readiness checks.

**Acceptance Criteria:**
1. Unauthenticated requests to WayStation `/api/*` return `401 Unauthorized`; insufficient role returns `403 Forbidden`.
2. Tampered IDC TCP payloads or invalid HMACs are rejected by `IDCTargetServer`.
3. Offline orders queue in SQLite and sync automatically once connectivity resumes without duplicates.
4. Backup + restore test recovers full database state cleanly.

---

## Open Questions (Please Confirm Before Phase 1)

1. **Business Type:** Is the primary target **QSR** (quick-service restaurant with combos/kitchen display), **full-service restaurant** (tables/courses), or **retail** (barcodes/SKUs/inventory)?
2. **Country & Tax Rules:** Which country and tax regime should be default? (e.g., **India GST** with CGST/SGST/IGST, **Turkey KDV**, or **US sales tax**? Tax-inclusive or tax-exclusive pricing?)
3. **Hardware Models:** Target OS (Linux/Windows/macOS) and any specific printer/drawer/scanner/payment-terminal models you plan to integrate later?
4. **Scale:** Expected number of stores and tills per store (e.g., 1 store / 2–8 tills, or multi-store fleet)?
5. **Cashier Interface:** Preferred UI for cashiers — **CLI** for Phase 1 followed by **Web UI** (served by WayStation), **Desktop**, or **Android**?
6. **Clean-Room Policy Clarification:** Keep all secrets/credentials synthetic (never copying real store passwords or AD credentials), and only reference structural patterns (like Z-report fields and error codes).

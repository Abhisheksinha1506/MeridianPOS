# MeridianPOS — Architecture & Module Mapping

`MeridianPOS` is a clean-room, cross-platform Python 3 platform providing equivalent architectural capabilities to the reference store-terminal stack without copying any proprietary code, binaries, schemas, or secrets.

---

## 1. Module Responsibility Mapping

| Reference Component | MeridianPOS Module | Responsibilities |
| :--- | :--- | :--- |
| Reference Provisioning & Domain Tools | `meridian_pos.provisioning` | Declarative device profiles (`POS`, `KVS`, `CSO`, `ORB`, `BOS`), ordered plugin pipeline, OS changes behind a dry-run guard, resume after a reboot, domain trust check |
| `GUM/` | `meridian_pos.updates` | HMAC-signed manifests, SHA-256 verification, applicability filtering (role/market/version), staging with rollback, jittered poller, deferral while a shift is open, XML update ledger |
| `Large_dump/Startup.ps1` + `Newpos61` | `meridian_pos.runtime` | Signed BO sync, diagnostics upload, register (cart, GST, discounts, split payment, shifts, returns, cash, stock), kitchen orders, cashier console, WayStation HTTP(S) server and web console |
| `Large_dump/FisManTR` + `OKCDriver` | `meridian_pos.peripherals` | Hardware Abstraction Layer (`FiscalDevice`, `PaymentTerminal`, `CashDrawer`, `CustomerDisplay`), X- and Z-reports with GST rate buckets built from register sales, SOD/EOD/FCU update jobs, simulated EFT-POS terminal |
| `Large_dump/IDCTransferClient` | `meridian_pos.transfer` | Store-and-forward Item Detail Capture (IDC) queue, background sender with backoff, TCP receiver, TLS and per-terminal HMAC |
| `Runasadmin.exe` + `AppList.xml` + `log4net` | `meridian_pos.core` | Hierarchical config, SQLite persistence, migrations, backup and restore, PBKDF2/HMAC auth & RBAC, manifest signing, SHA-256 allowlisted command runner, rotating logs |

---

## 2. Dependency & Integration Diagram

```mermaid
flowchart TB
    CLI["meridian_pos.cli (Entry Point)"] --> Core["meridian_pos.core (Config, SQLite, Security, Logging)"]
    CLI --> Prov["meridian_pos.provisioning (Profiles, Plugins, Trust)"]
    CLI --> Upd["meridian_pos.updates (OTA/GUM Package Manager)"]
    CLI --> Run["meridian_pos.runtime (BootSync, Register, WayStation)"]
    CLI --> Periph["meridian_pos.peripherals (HAL, FiscalManager, PaymentDriver)"]
    CLI --> Xfer["meridian_pos.transfer (IDC Client & Receiver)"]

    Prov --> Core
    Upd --> Core
    Run --> Core
    Run --> Periph
    Run --> Xfer
    Periph --> Core
    Xfer --> Core
```

---

## 3. Database Schema (SQLite)

All persistent state is stored in a single SQLite database (`meridian_pos.db`) managed by `meridian_pos.core.database`. `PRAGMA user_version` counts the applied `MIGRATIONS`; add a new entry for each change and never edit a released one:
- `terminals`: `terminal_id`, `store_id`, `market`, `role`, `ip_address`, `image_version`, `status`, `business_date`, `last_heartbeat`
- `provisioning_runs`: `run_id`, `terminal_id`, `profile_name`, `status`, `reboot_required`, `started_at`, `completed_at`, `details_json` (finished steps), `profile_json` and `applied_os` (used to resume; a dry run and a real run never continue each other)
- `update_ledger`: `package_id`, `version`, `status` (`staged`, `not_applicable`, `failed`, `bad_checksum`, `deferred`), `checksum`, `reason`, `updated_at`
- `sales`: the only source of sales figures for shift totals, Z-reports, and IDC. `sale_id`, `idempotency_key`, `invoice_no`, `financial_year`, `shift_id`, `terminal_id`, `business_date`, `operator`, `status` (`pending_payment`, `committed`, `cancelled`), `subtotal_paise`, `cgst_paise`, `sgst_paise`, `igst_paise`, `round_off_paise`, `total_paise`, `tendered_paise`, `change_paise`, `items_json`, `receipt_text`, `created_at`, `committed_at`
- `fiscal_z_reports`: `z_no`, `store_id`, `terminal_id`, `business_date`, `receipt_count`, `void_count`, `gross_cents`, `tax_cents`, `cumulative_gross_cents`, `cumulative_tax_cents`, `xml_payload`, `created_at`. One row per terminal and business date. `*_cents` columns hold minor units (paise)
- `idc_queue`: written in the same transaction as the sale. `batch_id` (the `sale_id`), `terminal_id`, `payload_json`, `status` (`pending`, `sent`, `failed`), `attempts`, `last_error`, `created_at`, `sent_at`
- `users`, `products`, `product_modifiers`, `combo_meals`: logins and catalog
- `shifts`, `cash_movements`: opening float, drops, pickups, paid in and out, counted cash, and who approved cash taken out
- `sale_tenders`, `return_tenders`: each payment and refund, with its state, so that recovery can reverse or finish it. `manual` = 1 marks a payment that staff confirmed with a reference; recovery never reverses or confirms it
- `sale_returns`: credit notes for returns and voids. The original sale never changes
- `invoice_sequences`, `credit_note_sequences`: one number series per financial year
- `stock_items`, `stock_movements`: stock level and its history
- `kitchen_orders`: created with the sale; `queued`, `preparing`, `ready`, `served`
- `app_state`: small values such as the last applied manifest version
- `audit_logs`: `id`, `actor`, `action`, `level`, `detail`, `created_at`, `entry_hash` (covers the entry and the hash before it; empty for entries from before version 8)
- `received_batches`: batches saved by `idc-receive`

---

## 4. WayStation HTTP(S)/JSON API Contract

`meridian_pos.runtime.waystation` serves the web console at `/` and this API. A bind to another address than loopback needs TLS. Every `/api/*` route except the login needs `Authorization: Bearer <token>`: a missing or invalid token gives `401`, a role without permission gives `403`. Repeated failed logins give `429`. Amounts are integer paise.

The `display` role may only call `/api/me`, `/api/kitchen`, and the `BumpOrder` workflow. `GET` and `POST /api/touch/calibration` (technician, admin) return the calibration targets and the correction for three touches. The server never applies a correction: the technician runs the returned `touch-calibrate` command on the machine with the panel.

- `GET /health` -> `200 {"status": "ok", "business_date": "YYYY-MM-DD"}` (no login)
- `POST /api/login`, `GET /api/me`
- `GET /api/catalog`, `POST /api/cart/price`
- `GET /api/shift`, `POST /api/shift/open`, `POST /api/shift/close`, `POST /api/cash`
- `GET /api/sales`, `POST /api/sales`, `POST /api/returns`, `POST /api/voids`, `POST /api/payments/upi-qr`. Changes need an `idempotency_key`; the same key gives the same result
- `GET /api/returns/pending`, `POST /api/returns/confirm`, `POST /api/returns/cancel` (with approval): refunds that staff make outside MeridianPOS. A return or void with `refunds_due` has no credit note until they are confirmed
- `409` with `payment_held: true` means that the customer has paid but the sale is not saved. Repeat exactly the same request
- `GET /api/stock`, `POST /api/stock/adjust` (supervisor or admin)
- `GET /api/kitchen`
- `GET /api/reports/x`, `GET /api/reports/z` (supervisor or admin)
- `GET /api/nodes`, `POST /api/nodes/heartbeat`
- `POST /api/workflows/execute` -> `GetNodeStatusList`, `FilterAuditLogs`, `ToggleAutoBusinessDay`, `OpenBusinessDay`, `CloseBusinessDay` (runs end-of-day), `BumpOrder`

---

## 5. Signed Files

Store shares and update folders hold a `manifest.json` of the form `{"payload": {...}, "signature": "..."}`. The signature is Ed25519, or an HMAC-SHA256 if the key file holds a shared key, with a separate purpose for each kind of manifest. A terminal refuses a changed manifest, a changed file, and a manifest older than the last one it applied.

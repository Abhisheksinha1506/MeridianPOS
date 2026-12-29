![MeridianPOS Cover](docs/cover.png)

# MeridianPOS

**Offline-first, zero-licensing-fee Point of Sale (POS), Kitchen Display (`KVS`), and Store Operations platform for Quick-Service Restaurants, cafes, and retail counters — running on Linux, Windows, and Android.**

**Website:** https://meridian-pos.vercel.app/

Built to keep checkout lines moving even when the internet drops, MeridianPOS combines fast touch/keyboard billing, local SQLite crash-safety, split payments, country-ready tax compliance (`IN`, `US`, `GB`, `EU`), and strict anti-theft controls without recurring per-terminal SaaS fees or bloated external dependencies.

![MeridianPOS Architecture](docs/architecture.svg)

---

## Why Stores Choose MeridianPOS

- **Zero Downtime When Internet Drops:** Every sale, shift, inventory deduction, kitchen ticket, and receipt is committed locally first in crash-safe SQLite (WAL mode). Back-office telemetry queues automatically and syncs when connectivity returns.
- **Fast Counter & Keyboard-Only Billing:** Instant local SKU/name search (`F2`), global USB barcode scanner auto-capture, Hold/Recall parked bills (`F8`), split tenders (`Cash + UPI + Card`), and one-key checkout (`F9`) keep peak-hour queues moving.
- **India GST & Multi-Country Tax Ready (`IN`, `US`, `GB`, `EU`):**
  - Switch store country in **Manager → Store & Country Setup** or via `meridian-pos store-setup` to adapt currency (`INR`, `USD`, `GBP`, `EUR`), tax rules (`CGST + SGST`, `IGST`, `Sales Tax`, `VAT`), HSN codes, tax-inclusive or tax-exclusive pricing, optional rounding to ₹1, financial year numbering, and receipt headers.
  - IGST and rounding are store settings and are off by default. Counter sales normally use CGST + SGST; ask your accountant before you turn IGST on.
  - Changes to the country, tax type, or rounding are blocked while a shift is open or an End-of-Day Z-report is pending, so that one report never mixes two sets of rules.
- **Built-In Kitchen & Order Ready Screens (`KVS` / `ORB`):** Route paid orders straight to kitchen prep screens and customer pickup boards (`queued → preparing → ready → served`) on any browser or Android tablet (`?kiosk=1&beep=1&screen=kitchen`).
- **Anti-Theft & Cash Accountability:** Blind shift closes with cash variance tracking, supervisor approval for voids, returns, discounts, manual cash-drawer opens, and cash taken out of the drawer, plus immutable XML/JSON Z-reports. The audit log is hash-chained: `audit-verify` finds edited entries and entries deleted from the middle. It cannot detect a cut-off end or a complete rewrite of the log.
- **Hardware-Ready Counter Integration:** Supports raw ESC/POS 58mm/80mm thermal printers and RJ11 cash drawers over LAN (TCP `9100`), USB, or Bluetooth SPP (`printer_mode` in `store.ini`), UPI QR codes with the exact amount, and an interface for a card terminal SDK (none is included).
- **Runs Anywhere (`Linux`, `Windows`, `Android`):** Zero external runtime dependencies on Linux/Android (Python 3.11+ stdlib + SQLite; `tzdata` on Windows), with idempotent installers for `systemd`, Windows Scheduled Tasks, Android Termux, and PWA kiosk mode.

---

## Architecture

```mermaid
flowchart TB
    CLI["meridian_pos.cli<br/>(Unified CLI & Console)"] --> Core["meridian_pos.core<br/>(Config, SQLite, Localization, Auth/RBAC, Ed25519 Signing, Backup)"]
    CLI --> Prov["meridian_pos.provisioning<br/>(Profiles, OS Plugins, Touch Calibration, Resume)"]
    CLI --> Upd["meridian_pos.updates<br/>(Signed Manifests, Staging/Rollback, Poller)"]
    CLI --> Run["meridian_pos.runtime<br/>(Register, Cart, Returns, Cash, Stock, KVS/ORB, WayStation)"]
    CLI --> Periph["meridian_pos.peripherals<br/>(HAL, ESC/POS, FiscalManager, Z-Reports, Simulators)"]
    CLI --> Xfer["meridian_pos.transfer<br/>(IDC Queue, Sender, TLS+HMAC Receiver)"]

    Run --> Core
    Run --> Periph
    Run --> Xfer
    Prov --> Core
    Upd --> Core
    Periph --> Core
    Xfer --> Core
```

### Crash-Safe Sale & Telemetry Flow

```mermaid
sequenceDiagram
    actor Cashier
    participant Register as SaleService
    participant Terminal as Staff or PaymentTerminal
    participant DB as SQLite (WAL)
    participant IDC as IDCSender

    Cashier->>Register: complete_sale(cart, tenders, idempotency_key)
    Register->>DB: Check idempotency_key (return stored receipt if committed)
    Register->>DB: Insert pending_payment sale & reserve tenders
    Note over Cashier,Terminal: manual: the payment is taken first, and its reference is part of the tender
    Register->>Terminal: authorize(non-cash tenders), only with a connected terminal
    Terminal-->>Register: approval_code
    Register->>DB: Atomic TX: assign FY invoice, commit sale, settle tenders,<br/>deduct stock, create kitchen order, enqueue idc_queue
    Register-->>Cashier: SaleReceipt + open drawer (cash only) / print
    IDC->>DB: Poll pending batches
    IDC-->>IDC: Push via TLS + per-terminal HMAC
```

---

## Quickstart

### 1. Run the Test Suite & Lint

```bash
make lint
make test
# or: python3 -m unittest discover -s tests -t . -p "test_*.py" -v
```

### 2. Initialize Users, Country & Catalog

```bash
# Create an admin and a cashier (passwords are prompted securely)
python3 -m meridian_pos user-add --username boss --role admin
python3 -m meridian_pos user-add --username cash1 --role cashier --admin boss

# Configure country (IN, US, GB, or EU) and country-specific store fields
python3 -m meridian_pos store-setup --admin boss

# Import the sample catalog
python3 -m meridian_pos catalog-import --file config/catalog_sample.json --admin boss
```

### 3. Start the Web Console (WayStation)

```bash
python3 -m meridian_pos waystation --host 127.0.0.1 --port 8080
```

Open `http://127.0.0.1:8080/` for the **Till**, **Kitchen (`KVS`)**, **Ready Board (`ORB`)**, **Manager** (Store & Country Setup, X/Z-reports, Stock, Terminals, Audit Log), and **Touch** calibration screens.

> **TLS Requirement:** Binding to any non-loopback address requires `--tls-cert` and `--tls-key`.

### 4. Interactive Cashier Console (CLI)

```bash
python3 -m meridian_pos register
```

```text
login cash1
open-shift 50000 2026-12-27
add QSR-BGR-01 2
discount order 10% boss
pay card 10000 cash 50000
return FY26-27/000001 "cold food" QSR-BGR-01=1 boss
cash safe_drop 5000 evening drop
close-shift 60000
```

`cash safe_drop`, `pickup`, and `paid_out` ask for a supervisor. A card, UPI, or voucher payment asks for its reference.

---

## Card, UPI, and Voucher Payments

MeridianPOS is not connected to a bank or payment provider. **It cannot check that money arrived; your staff do.** `[peripherals] payment_mode` in `store.ini` (or `MERIDIAN_PAYMENT_MODE`) selects how these payments work:

- `manual` (default)
  - **UPI:** set the store's UPI ID in **Store & Country Setup**. The till shows a QR code with that ID and the exact amount. The cashier checks the bank app or sound box, then types the UPI reference. Each UPI reference works only once per till database; separate tills do not see each other's references.
  - **Card and meal voucher:** the cashier charges the amount on your own card machine, then types the approval code. Card numbers are refused.
  - **Refunds:** the till lists each refund with its original reference. Staff refund the money outside MeridianPOS and type the refund reference; only then is the credit note issued. Unfinished refunds are under **Return or void**, or `finish-returns` in the console.
  - **A crash or a failed save after the customer paid:** the payment is kept. Press **Pay** again to finish the sale, or refund the customer and close the entry with `payment-review`.
- `simulated`: for demos and tests. No money moves, and the till shows a warning.

---

## CLI Reference

| Command | Purpose |
| :--- | :--- |
| `register` | Interactive cashier console |
| `waystation` | Start the HTTP(S) web console, API, IDC sender, and update poller |
| `store-setup` | Select country (`IN`, `US`, `GB`, `EU`) and configure country-specific fields |
| `user-add`, `user-disable`, `user-enable`, `user-password-reset` | Manage RBAC users (`admin`, `supervisor`, `cashier`, `technician`, `display`) |
| `menu-check`, `catalog-import` | Validate menu CSV and import catalog JSON |
| `fiscal-sod`, `fiscal-eod` | Run Fiscal Start-of-Day / End-of-Day (XML or `--json` Z-report) |
| `backup`, `restore`, `recover` | Online SQLite backup (also removes sent IDC batches older than `log_history_days`), verified restore, and crash recovery |
| `payment-review` | Inspect and resolve unreversed electronic payments |
| `audit-verify` | Check the hash chain of the audit log |
| `idc-flush` | Flush queued IDC telemetry batches |
| `idc-receive` | Run the back-office receiver, which saves each batch to its database before it confirms it |
| `manifest-keygen`, `store-share-sign`, `store-sync` | Generate Ed25519 manifest keys, sign a Back-Office share, and sync |
| `update-sign`, `update-check`, `update-ledger` | Sign updates, verify and stage them (MeridianPOS does not install them), and export the XML update ledger |
| `provision`, `provision-resume` | Apply a device profile (`--apply-os` for real OS changes) and resume after reboot |
| `touch-calibrate` | Apply or reset `xinput`/udev touch calibration |
| `sale-demo` | Run a synthetic end-to-end sale in a temporary database, never in the store's own (`--scratch-db FILE` keeps it) |

---

## Deployment

### Docker

```bash
docker build -f deploy/Dockerfile -t meridian-pos .
```

### Linux (`systemd` — Recommended for Store Terminals)

```bash
sudo deploy/install_linux.sh
```

Generate a private CA, per-terminal TLS certificates, and IDC keys with `deploy/make_store_keys.sh`, and run a non-destructive disaster recovery drill with `python3 deploy/dr_drill.py`.

### Windows (PowerShell / Administrator)

```powershell
.\deploy\install_windows.ps1
```

Installs to `C:\Program Files\MeridianPOS`, stores config and SQLite data under `C:\ProgramData\MeridianPOS`, adds `meridian-pos.bat` to `PATH`, and registers `MeridianWayStation`, `MeridianBackup`, and `MeridianProvisionResume` Scheduled Tasks under a dedicated non-admin `meridian` service account. Generate keys with `.\deploy\make_store_keys.ps1 -OutDir C:\keys POS01=127.0.0.1`.

### Android (Browser Kiosk & Termux)

1. **Browser Kiosk / PWA Client (recommended for multi-device stores):**
   Open `https://<waystation-ip>:8443/` in Chrome on Android (or `?kiosk=1&beep=1&screen=kitchen` / `screen=board`) and tap **Add to Home screen** to launch it as a full-screen standalone app via `manifest.webmanifest`.
2. **Standalone Terminal (Termux):**
   Install [Termux](https://termux.dev/) on Android 8+ and run:
   ```sh
   sh deploy/install_android.sh
   ```
   Installs `meridian-pos` and `meridian-waystation` into `$PREFIX/bin` with config/data under `~/.config/meridian-pos` and `~/.local/share/meridian-pos`.

---

## Current Scope & Hardware Notice

- Real ESC/POS 58mm/80mm thermal printers and RJ11 cash drawers are supported via `[peripherals] printer_mode = tcp | device_file` in `store.ini`; automatic card or UPI confirmation needs a provider SDK behind `PaymentTerminal` in [hal.py](meridian_pos/peripherals/hal.py), and none is included.
- An upgrade changes the database, and an older version cannot open it afterwards. Run `backup` before you upgrade. Everyone must log in again once.
- Sample tax rates in `config/catalog_sample.json` are placeholders; confirm actual tax rates, HSN codes, and legal invoice fields with an accountant before production use.

## Additional Makefile & Package Targets

- `make run-waystation` — Start WayStation on `127.0.0.1:8080`
- `make clean` — Remove `__pycache__`, `.pytest_cache`, `build/`, and `dist/`
- `pip install -e .` — Install `meridian-pos` CLI entry point (`meridian_pos.cli:main`) via `pyproject.toml`

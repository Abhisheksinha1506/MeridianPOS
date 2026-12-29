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
  - Switch store country in **Manager → Store & Country Setup** or via `meridian-pos store-setup` to adapt currency (`INR`, `USD`, `GBP`, `EUR`), tax rules (`CGST + SGST`, `IGST`, `Sales Tax`, `VAT`), HSN codes, tax-inclusive or tax-exclusive pricing, automatic ₹1 round-off, financial year numbering, and receipt headers.
  - Country switches are automatically blocked while a shift is open or an End-of-Day Z-report is pending, preventing mixed-currency financial reports.
- **Built-In Kitchen & Order Ready Screens (`KVS` / `ORB`):** Route paid orders straight to kitchen prep screens and customer pickup boards (`queued → preparing → ready → served`) on any browser or Android tablet (`?kiosk=1&beep=1&screen=kitchen`).
- **Anti-Theft & Cash Accountability:** Blind shift closes with cash variance tracking, supervisor approval gates for voids, returns, discounts, and manual cash-drawer opens, plus tamper-evident audit logs and immutable XML/JSON Z-reports.
- **Hardware-Ready Counter Integration:** Supports raw ESC/POS 58mm/80mm thermal printers and RJ11 cash drawers over LAN (TCP `9100`), USB, or Bluetooth SPP (`printer_mode` in `store.ini`), dynamic UPI QR URIs, and a clean HAL for acquirer card/EFT-POS SDKs.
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
    participant Terminal as PaymentTerminal
    participant DB as SQLite (WAL)
    participant IDC as IDCSender

    Cashier->>Register: complete_sale(cart, tenders, idempotency_key)
    Register->>DB: Check idempotency_key (return stored receipt if committed)
    Register->>DB: Insert pending_payment sale & reserve tenders
    Register->>Terminal: authorize(non-cash tenders)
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
| `backup`, `restore`, `recover` | Online SQLite backup, verified restore, and crash recovery |
| `payment-review` | Inspect and resolve unreversed electronic payments |
| `idc-flush` | Flush queued IDC telemetry batches |
| `manifest-keygen`, `store-share-sign`, `store-sync` | Generate Ed25519 manifest keys, sign a Back-Office share, and sync |
| `update-sign`, `update-check`, `update-ledger` | Sign, verify/stage updates, and export the XML update ledger |
| `provision`, `provision-resume` | Apply a device profile (`--apply-os` for real OS changes) and resume after reboot |
| `touch-calibrate` | Apply or reset `xinput`/udev touch calibration |
| `sale-demo` | Run a synthetic end-to-end sale in a scratch database |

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

- Real ESC/POS 58mm/80mm thermal printers and RJ11 cash drawers are supported via `[peripherals] printer_mode = tcp | device_file` in `store.ini`; EFT-POS card/UPI acquirer SDKs sit behind [hal.py](meridian_pos/peripherals/hal.py) and currently use simulators until vendor SDK credentials/docs are wired.
- Sample tax rates in `config/catalog_sample.json` are placeholders; confirm actual tax rates, HSN codes, and legal invoice fields with an accountant before production use.

## Additional Makefile & Package Targets

- `make run-waystation` — Start WayStation on `127.0.0.1:8080`
- `make clean` — Remove `__pycache__`, `.pytest_cache`, `build/`, and `dist/`
- `pip install -e .` — Install `meridian-pos` CLI entry point (`meridian_pos.cli:main`) via `pyproject.toml`

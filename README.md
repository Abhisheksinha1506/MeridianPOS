![MeridianPOS Cover](docs/cover.png)

# MeridianPOS

**MeridianPOS** is a clean-room, cross-platform Python 3.11+ store-terminal, provisioning, OTA update, fiscal, payment-abstraction, and telemetry platform. Built using **only the Python standard library and SQLite** (plus the `tzdata` timezone package on Windows), it delivers an end-to-end, crash-safe point-of-sale stack—from cashier register and kitchen displays to signed OTA updates and store-and-forward telemetry.

---

## Key Capabilities

- **Minimal Dependencies:** Pure Python 3.11+ standard library + SQLite (WAL mode) on Linux. Windows also needs `tzdata`, because it has no timezone database of its own.
- **Multi-Country Localization (`IN`, `US`, `GB`, `EU`):**
  - Select a country in the **Web Console** (**Manager → Store & Country Setup**) or via `meridian-pos store-setup` to dynamically render country-specific store fields (e.g., `GSTIN` for India, `EIN / State Tax ID` + `State` for US, `VAT Registration Number` for UK, `EU VAT ID` for EU).
  - Automatically adapts **currency** (`INR`, `USD`, `GBP`, `EUR`), **tax engine** (`CGST + SGST` split vs. single `Sales Tax` / `VAT`), **financial year** numbering (`Apr–Mar` vs. `Jan–Dec`), **receipt headers**, and **available tenders** (e.g., `UPI` enabled for India).
- **Crash-Safe Register & Split Tenders:** Integer minor-unit (`paise`/`cents`/`pence`) arithmetic, idempotent sales & returns, line/order discounts with supervisor RBAC approval, split tenders (`cash`, `card`, `upi`, `meal_voucher`), blind shift close with variance tracking, and crash recovery.
- **Kitchen & Ready Screens (`KVS` / `ORB`):** Real-time order queue (`queued → preparing → ready → served`) with dedicated `display` role, kiosk mode (`?kiosk=1&beep=1&screen=kitchen`), and optimistic concurrency.
- **WayStation Web Console & API:** Embedded HTTP(S) server with vanilla HTML/CSS/JS UI, Bearer token auth, PBKDF2-HMAC-SHA256 passwords, login throttling (`429`), CSP headers, and mandatory TLS for non-loopback binds.
- **Fiscal & Peripherals HAL:** Hardware Abstraction Layer (`CashDrawer`, `ReceiptPrinter`, `BarcodeScanner`, `CustomerDisplay`, `FiscalDevice`, `PaymentTerminal`), Start-of-Day / End-of-Day, and immutable XML/JSON Z-reports.
- **Store-and-Forward IDC Telemetry:** SQLite-backed `idc_queue` written atomically in the sale/Z-report transaction, background `IDCSender` with backoff, and `IDCTargetServer` with TLS + per-terminal HMAC-SHA256.
- **Signed OTA Updates & Back-Office Sync:** Purpose-scoped HMAC-SHA256 manifests, SHA-256 verification, market/role/version applicability filtering, shift-open deferral, and atomic staging with rollback.
- **Device Provisioning & Touch Calibration:** Declarative JSON profiles (`POS`, `KVS`, `ORB`, `CSO`), ordered plugin pipeline (`network`, `display`, `identity`, `domain_trust`, `security_policy`, `service_orchestration`) behind a `--apply-os` dry-run guard, reboot resume, and 3-point `xinput`/udev touch calibration.

---

## Architecture

```mermaid
flowchart TB
    CLI["meridian_pos.cli<br/>(Unified CLI & Console)"] --> Core["meridian_pos.core<br/>(Config, SQLite, Localization, Auth/RBAC, Signing, Backup)"]
    CLI --> Prov["meridian_pos.provisioning<br/>(Profiles, OS Plugins, Touch Calibration, Resume)"]
    CLI --> Upd["meridian_pos.updates<br/>(Signed Manifests, Staging/Rollback, Poller)"]
    CLI --> Run["meridian_pos.runtime<br/>(Register, Cart, Returns, Cash, Stock, KVS/ORB, WayStation)"]
    CLI --> Periph["meridian_pos.peripherals<br/>(HAL, FiscalManager, Z-Reports, Simulators)"]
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
    Register-->>Cashier: SaleReceipt + open drawer / print
    IDC->>DB: Poll pending batches
    IDC-->>IDC: Push via TLS + per-terminal HMAC
```

---

## Directory Structure

```text
MeridianPOS/
├── config/
│   ├── store_default.ini           # Store, network, update, security & storage settings
│   ├── store_prod.example.ini      # Production example for a POS with TLS and IDC keys
│   ├── menu_template.csv           # Spreadsheet template for menu import
│   ├── catalog_sample.json         # Sample products, modifiers & combos
│   └── profiles/                   # Provisioning profiles: POS, KVS, ORB, CSO
├── deploy/
│   ├── Dockerfile                  # Multi-stage test + runtime image
│   ├── install_linux.sh            # Idempotent systemd Linux installer
│   ├── install_windows.ps1         # Idempotent PowerShell Windows installer (Scheduled Tasks)
│   ├── requirements-windows.txt    # Pinned tzdata package for the Windows installer
│   ├── make_store_keys.sh          # Private CA, TLS certificates & IDC keys per terminal (Linux/macOS)
│   ├── make_store_keys.ps1         # Private CA, TLS certificates & IDC keys per terminal (Windows)
│   ├── meridian-*.service, .timer  # WayStation, daily backup, provisioning resume units
│   └── dr_drill.py                 # Automated disaster recovery drill
├── docs/                           # Cover art, architecture specs & roadmap
├── meridian_pos/
│   ├── core/                       # Config, SQLite & migrations, localization, security, signing, backup, logs
│   ├── provisioning/               # Profiles, guarded OS plugins, touch calibration, resume
│   ├── updates/                    # Signed manifests, atomic staging with rollback, poller
│   ├── peripherals/                # HAL interfaces, simulators, FiscalManager
│   ├── transfer/                   # IDC queue, background sender, TLS+HMAC receiver
│   ├── runtime/                    # Register, cart, returns, cash, stock, kitchen, console, WayStation
│   ├── web/                        # Web console (vanilla HTML, CSS, JavaScript)
│   └── cli.py                      # Unified CLI (`python3 -m meridian_pos`)
├── tests/                          # 225 automated unit & integration tests
├── Makefile
└── pyproject.toml
```

---

## Quickstart

### 1. Run the Test Suite

```bash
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

Open `http://127.0.0.1:8080/` for the **Till**, **Kitchen (`KVS`)**, **Ready Board (`ORB`)**, **Manager** (including **Store & Country Setup**, X/Z-reports, Stock, Terminals, Audit Log), and **Touch** calibration screens.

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

A cashier needs a supervisor name and password for each `discount` command, also to change an earlier discount.

---

## CLI Reference

| Command | Purpose |
| :--- | :--- |
| `register` | Interactive cashier console |
| `waystation` | Start the HTTP(S) web console, API, IDC sender, and update poller |
| `store-setup` | Select country (`IN`, `US`, `GB`, `EU`) and configure country-specific fields |
| `user-add`, `user-disable` | Manage RBAC users (`admin`, `supervisor`, `cashier`, `technician`, `display`) |
| `menu-check`, `catalog-import` | Validate menu CSV and import catalog JSON |
| `fiscal-sod`, `fiscal-eod` | Run Fiscal Start-of-Day / End-of-Day (XML or `--json` Z-report) |
| `backup`, `restore`, `recover` | Online SQLite backup, verified restore, and crash recovery |
| `payment-review` | Inspect and resolve unreversed electronic payments |
| `idc-flush` | Flush queued IDC telemetry batches |
| `store-share-sign`, `store-sync` | Sign a Back-Office share and apply its config/catalog |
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

### Linux (`systemd`)

```bash
sudo deploy/install_linux.sh
```

Generate a private CA, per-terminal TLS certificates, and IDC keys with `deploy/make_store_keys.sh`, and run a non-destructive disaster recovery drill with `python3 deploy/dr_drill.py`.

- **OS provisioning:** `--apply-os` runs as root and keeps its database, log, `reboot.flag`, and `trust_status.txt` in `/var/lib/meridian-pos-provisioning`. Root refuses any folder that another user can change. After an upgrade from an earlier version, run an unfinished `provision --apply-os` again from the start.

### Windows (PowerShell / Administrator)

```powershell
.\deploy\install_windows.ps1
```

Installs to `C:\Program Files\MeridianPOS`, stores config and SQLite data under `C:\ProgramData\MeridianPOS`, adds `meridian-pos.bat` to `PATH`, and registers `MeridianWayStation`, `MeridianBackup`, and `MeridianProvisionResume` Scheduled Tasks. An upgrade stops the running server for a short time. Generate keys on Windows with `.\deploy\make_store_keys.ps1 -OutDir C:\keys POS01=127.0.0.1`. The folder must be new, or made by this script; the script refuses a folder that other users can read. Certificates that an earlier version of this script made do not work with clients on Python 3.13 or newer; create new ones in a new folder.

- **Python:** Install 64-bit Python 3.11 or newer from python.org with "Install Python for all users", which puts it under `C:\Program Files`. The installer stops without it, because administrators and SYSTEM run it too, and ordinary users must not be able to change it.
- **Timezone data:** The installer downloads the pinned `tzdata` package from PyPI. Without internet, put the `.whl` file named in `deploy/requirements-windows.txt` in a folder and run `.\deploy\install_windows.ps1 -WheelDir <folder>`.
- **Service account:** The web server and the daily backup run as the local user `meridian`, which the installer creates without admin rights. Its random password is known only to Task Scheduler and changes with each installer run. A domain controller has no local users, and a company policy that restricts "Log on as a batch job" can block the tasks.
- **Permissions:** Only SYSTEM and Administrators can change `config`; `meridian` can read it. `meridian` can change `data`. Only SYSTEM and Administrators can use `provisioning`, where `--apply-os` keeps its state. Run `meridian-pos` commands, including `register`, from an Administrator prompt. The web till needs no special rights.
- **Other folders:** If `log_dir` or `backup_dir` in `store.ini` is outside `data`, give the account access: `icacls D:\backups /grant "meridian:(OI)(CI)M"`. The account has no login on other machines, so network shares that need one do not work.
- **Address and TLS:** Edit `WAYSTATION_ARGS` in `C:\ProgramData\MeridianPOS\config\waystation.env`. Copy certificate and key files into `config`; do not move them, because a moved file keeps its old permissions. Then restart the server: `Stop-ScheduledTask MeridianWayStation; Start-ScheduledTask MeridianWayStation`. Other machines also need a Windows firewall rule for the port.
- **Server problems:** `data\logs\waystation-console.log` shows the output of the latest start. The server starts again by itself about 5 seconds after it stops.
- **Upgrade from a version without the account:** Settings in `waystation.env` had no effect before and apply now. Run an unfinished `provision --apply-os` again from the start.
- **Remaining risk:** `meridian-pos` commands run as administrator but open files in `data`, which the server can change. Do not run them if you suspect that the server was taken over.
- **Remove:** Delete the three scheduled tasks and both `MeridianPOS` folders, then run `Remove-LocalUser meridian`. Keep a copy of `data` if you need the sales records.
- **Status:** GitHub Actions installs and starts MeridianPOS on Windows Server 2025 (`.github/workflows/windows.yml`). Not yet tested: a restart of the machine, Windows 11, and OS provisioning (`--apply-os`).

### Android (Browser Kiosk & Termux)

MeridianPOS supports Android tablets, handheld POS devices, and KVS/ORB displays in two modes:

1. **Browser Kiosk / PWA Client (recommended for multi-device stores):**
   Open `https://<waystation-ip>:8443/` in Chrome on Android (or `?kiosk=1&beep=1&screen=kitchen` / `screen=board`) and tap **Add to Home screen** to launch it as a full-screen standalone app via `manifest.webmanifest`.
2. **Standalone Terminal (Termux):**
   Install [Termux](https://termux.dev/) on Android 8+ and run:
   ```sh
   sh deploy/install_android.sh
   ```
   This installs `meridian-pos` and `meridian-waystation` into `$PREFIX/bin`, stores config/keys under `~/.config/meridian-pos` and SQLite data under `~/.local/share/meridian-pos`, and optionally registers a `~/.termux/boot/start-meridian-waystation.sh` script. Start the server with `meridian-waystation` and open `http://127.0.0.1:8080/`. OS provisioning (`--apply-os`) is not supported on Android; manage network and display settings through Android Settings or MDM.

---

## Current Scope & Hardware Notice

- Real thermal printer, cash drawer, barcode scanner, and EFT-POS card terminal adapters sit behind [hal.py](meridian_pos/peripherals/hal.py) and currently use simulators until vendor SDK documentation is provided.
- Sample tax rates in `config/catalog_sample.json` are placeholders; confirm actual tax rates and legal invoice fields with an accountant before production use.

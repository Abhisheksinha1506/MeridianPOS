# MeridianPOS

Pure Python 3.11+ standard-library + SQLite (WAL) store-terminal, provisioning, OTA update, fiscal, and telemetry platform (`tzdata` is the only external dependency, on Windows).

## Commands

```bash
make test       # Run full unittest suite
make lint       # Compile-check meridian_pos/ and tests/
make clean      # Remove __pycache__ and build artifacts
```

## Architecture

- `meridian_pos/cli.py`: Unified CLI (`python3 -m meridian_pos`)
- `meridian_pos/core/`: Config, SQLite schema/migrations (`DatabaseManager`), localization (`IN`/`US`/`GB`/`EU`), RBAC/PBKDF2 auth (`DBAuthManager`), HMAC/TLS (`signing.py`), online SQLite backup (`BackupManager`), audit logging, Windows ACLs
- `meridian_pos/runtime/`: Register (`ShiftManager`, `SaleService`), `Cart`, `ReturnService`, `CashManager`, `InventoryService`, `KitchenService` (`KVS`/`ORB`), `RegisterConsole`, `WayStationServer` + `WebApi`, `BootSynchronizer`
- `meridian_pos/peripherals/`: HAL interfaces (`hal.py`), `FiscalManager` (SOD/EOD Z-reports), ESC/POS, `qr.py`, `ManualPaymentTerminal` (default) and simulated devices
- `meridian_pos/transfer/`: Store-and-forward `idc_queue`, `IDCSender`, `IDCTargetServer` (TLS + per-terminal HMAC, saves to `received_batches`)
- `meridian_pos/updates/`: Signed `manifest.json` verification, `UpdateManager`, `UpdatePoller`
- `meridian_pos/provisioning/`: Declarative profiles (`POS`/`KVS`/`ORB`/`CSO`), `ProvisioningEngine`, guarded `--apply-os` plugins, 3-point touch calibration
- `meridian_pos/web/`: Vanilla HTML/CSS/JS WayStation UI

## Conventions

- **No external runtime dependencies** on Linux/macOS (stdlib + SQLite only; `tzdata` on Windows).
- **Integer minor-unit arithmetic** (`paise`/`cents`/`pence`) everywhere; never use floats for money.
- **Manual payments** (`manual = 1`) are money that has already moved: never void, delete, or confirm them automatically.
- **Database transactions** via `DatabaseManager.transaction(immediate=...)` must stay short and non-nested.
- **Security**: Non-loopback binds on `WayStationServer` and `IDCTargetServer` require TLS (and per-terminal keys for IDC).
- **Tests**: Add/update `unittest` cases in `tests/` and run `make test` and `make lint` before committing.

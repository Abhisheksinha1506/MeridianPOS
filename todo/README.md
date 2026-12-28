# MeridianPOS — Master Implementation TODO Index

This folder breaks down everything required to bring **MeridianPOS** to **100% functional parity** with the architecture and operational capabilities of `McDonalds_POS_Leak/`, adapted to our confirmed target profile:
- **Business:** Quick-Service Restaurant (QSR)
- **Tax:** India GST, intra-state (`CGST` + `SGST`), tax-exclusive, configurable per item
- **Platform:** Linux target, 1 store / 1 till initially (multi-device only after Auth + TLS), CLI-first then Web UI
- **Hardware & Data:** All hardware simulated behind HAL until vendor SDKs arrive; synthetic data/credentials only

---

## TODO Files by Component

| File | Scope | Reference Counterpart |
| :--- | :--- | :--- |
| [00_architecture_and_diagrams.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/00_architecture_and_diagrams.md) | End-to-end topology, sequence, state, and ER diagrams | Full Store Stack |
| [01_core_and_security.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/01_core_and_security.md) | Secrets, log rotation, SQLite backup/restore, allowlist | `Runasadmin.exe`, `AppList.xml`, `log4net.dll` |
| [02_pos_register_and_runtime.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/02_pos_register_and_runtime.md) | Interactive CLI, combos/modifiers, split tenders, voids/returns, cash mgmt, inventory | `Newpos61/` (`npApp.exe`, `np6-app.jar`, `POSdata/`) |
| [03_waystation_and_kds.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/03_waystation_and_kds.md) | Auth + TLS on WayStation, KVS/ORB kitchen routing, Web Cashier UI | `Newpos61/wayweb/` (`wayMain.js`, `wayWorkflow.js`) |
| [04_provisioning_and_domain.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/04_provisioning_and_domain.md) | Linux network/display/domain adapters, KVS/ORB/CSO profiles, reboot resume | `McDonalds Provisioning Tool/` + `McDonalds-EU/` |
| [05_global_update_manager.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/05_global_update_manager.md) | Signed manifests, jittered background poller, reboot window coordination | `GUM/` (`GUM.exe`, `GUM.xml`) |
| [06_fiscal_and_peripherals.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/06_fiscal_and_peripherals.md) | GST X/Z reports, vendor HAL adapters (printer, drawer, scanner, EFT-POS) | `FisManTR/` + `OKCDriver/` |
| [07_idc_transfer_and_sync.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/07_idc_transfer_and_sync.md) | TLS + HMAC on IDC TCP, SaleService->IDC wiring, BO catalog pull | `IDCTransferClient/` + `Startup.ps1` |
| [08_rollout_backup_and_deployment.md](file:///Users/abhisheksinha/Desktop/personal%20git/POS/MeridianPOS/todo/08_rollout_backup_and_deployment.md) | Linux rollout installer, systemd, Docker, healthchecks, DR drills | `YNOKC/MCD_Rollout.bat` + `Startup.ps1` |

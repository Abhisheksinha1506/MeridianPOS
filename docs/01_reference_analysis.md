# Reference Repository Architecture Analysis

> **Scope:** Independent architectural analysis of `McDonalds_POS_Leak/` conducted prior to clean-room design of `MeridianPOS`.
> **Policy:** Facts below are restricted to directly observed files, scripts, configurations, and logs. Unknowns and proprietary/binary internals are explicitly marked as **Unknown / Not Inspected (Binary)**.
> **Identifiers:** The store number, device number, network addresses, and domain name of the real store were replaced with synthetic values. They are not the observed ones.

---

## 1. Overall Repository Structure

The reference repository represents a Windows-based store terminal filesystem dump from **Store `TR-00000`**, **Device `01`** (`192.0.2.11`), organized into four top-level directories:

| Directory | Observed Purpose | Primary Technologies |
| :--- | :--- | :--- |
| `GUM/` | Global Update Manager client & package log (`GUM.xml`) | Windows native `.exe`, XML state log |
| `McDonalds Provisioning Tool/` | Modular hardware/OS staging & provisioning suite | .NET (`McD.Provisioning.*.dll`), PowerShell (`.ps1`/`.psm1`), INI/XML |
| `McDonalds-EU/` | Active Directory domain-join service & trust verification | Windows MSI/Service (`GADJoin.exe`), Batch (`.cmd`/`.bat`), `nltest.exe` |
| `Large_dump/` | Live terminal runtime (`Newpos61`), fiscal (`FisManTR`), payment (`OKCDriver`), telemetry (`IDCTransferClient`), rollout (`YNOKC`), and boot script (`Startup.ps1`) | C++/Java/JScript (`Newpos61`), .NET 2.0 (`IDCTransferClient`, `OKCDriver`), Batch/PowerShell |

---

## 2. Observed Functional Subsystems & Responsibilities

### 2.1 Boot & Store Synchronization (`Large_dump/Startup.ps1`)
- **Verified Behavior:**
  - Reads `Network.BO_SERVER` (`10`) from `McDonalds Provisioning Tool/config.ini` and substitutes the last octet of the terminal's active IPv4 address to derive the Back Office (BO) server IP (`192.0.2.10`).
  - Uploads local diagnostics (`sysinfo.txt`, `drwtsn32.log`, `log.txt`, `config.ini`, `selections.ini`, `GUM.log`) to `\\<BO_IP>\NewPos\POSinfo\POS<num>\`.
  - Syncs global `Bin`, `POSData/*.xml`, and per-terminal configs (`start.np6`, `np6shell.bat`, `np6setenv.bat`, `Bump.ini`) from the BO share.
  - Starts `np6shell.bat` and optionally `NGCODMain.exe`.

### 2.2 Core POS Runtime & WayStation (`Large_dump/Newpos61/`)
- **Entry Points:** `bat/np6shell.bat` launches `updtmain.exe` wrapping `npApp.exe`; `bat/start.npsharp` launches `npapp.exe` and `javaw -jar np6-app.jar`.
- **WayStation Web UI (`wayweb/`):** Browser-based monitoring console (`wayMain.js`, `wayWorkflow.js`, `wayAjax.js`) using XML-RPC (`ExecuteWorkflow` / `WAY_GetPosProductionList`) to poll `POS` and Kitchen Production (`PROD`) nodes, display business date, and trigger local workflows (`WAY_ShowManagerMenu`, `WF_WAYNPAuditFilter`, `WAY_TurnAutomaticChangeDayOn_Off`).
- **Utilities (`bin/startrun.js`, `bin/Security/`):** JScript command wrapper (`WScript.Shell`) logging exit codes; Java/native security utilities (`Security.exe`, `secEditor.jar`, `vk-gui.jar`).
- **Unknowns:** Internal business logic inside compiled `npApp.exe`, `updtmain.exe`, and `np6-app.jar` (not decompiled per clean-room policy).

### 2.3 Device Provisioning (`McDonalds Provisioning Tool/`)
- **Architecture:** .NET UI host (`McD.Provisioning.Windows.UI.exe`) + 17 plugin DLLs (`Plugins/McD.Provisioning.Windows.Plugins.*.dll`) + PowerShell library (`Provisioning.psm1`) + ordered per-role scripts (`PowershellScripts/*.ps1`).
- **Configuration:** `config.ini` defines market/network/AD defaults and device-role templates (`POS`, `KVS`, `CSO`, `ORB`, `MOS`); `Profiles/TR00000POS01.xml` defines static IP (`192.0.2.11/24`), dual monitors (`1024x768` + `800x600`), timezone (`Turkey Standard Time`), AD OU, auto-logon (`NewPOS`), and 13 ordered PowerShell tasks.
- **Privilege Elevation:** `Runasadmin.exe` + `AppList.xml` (SHA-256 allowlisted executables).
- **Reboot Coordination:** `Provisioning.psm1` (`Require-Reboot`) writes `reboot.flg` to resume multi-stage provisioning across restarts.

### 2.4 Global Update Manager (`GUM/`)
- **Verified Behavior:** Polls `\\192.0.2.10\GUM` for `.gum` packages with jittered timeouts (`timeout=1200`, `timeout_jitter=600`). Evaluates applicability against `hw_model`, `major_version_no`, `minor_version_no`, and `market`, and logs outcomes into `<installed>`, `<not_applicable>`, `<failed>`, and `<bad_crc>` in `GUM.xml`.

### 2.5 Active Directory Join & Trust (`McDonalds-EU/`)
- **Verified Behavior:** Installs `GADJOIN` Windows service (`GADJoinServiceInstaller.msi` via `msi_install.cmd`) and verifies domain trust via `nltest.exe /SC_Query:store.example` (`Verify_trust.bat` -> `trust_status.txt`).

### 2.6 Fiscalization, EFT-POS & Telemetry (`Large_dump/FisManTR/`, `OKCDriver/`, `IDCTransferClient/`, `YNOKC/`)
- **FisManTR:** Manages Turkish fiscal printer operations (`SOD.bat` Start-of-Day, `eod.bat` End-of-Day, `fcuUpdate.bat` firmware update with `busymsg.exe` and `.ctl`/`.upd` flag files) and stores Z-reports in `KZR/*.xml` (multi-rate KDV/VAT tax buckets, cumulative totals, Z-number, payment breakdowns).
- **OKCDriver:** Bridges POS to Verifone/Ingenico ÖKC/EFT-POS terminals (`devices.xml`: `COM2` @ `115200` baud or Ethernet port `12345`, acquirer ID, timeouts, GUI prompts; `eftpos.cfg`: debug logging, slip rotation; `Errors.xml`: standardized fiscal/device error codes).
- **IDCTransferClient:** .NET 2.0 Windows service polling every `TimerPeriyot=10` to send `IDC008.dat` to `192.0.2.20:8888`, with `FailedData.dat` retry queue.
- **YNOKC:** Rollout orchestrator (`MCD_Rollout.bat`) deploying `OKCDriver`, `FisManTR`, and `NewPos61`, importing registry keys, registering COM interop assemblies via `RegAsm.exe`, and removing deprecated DLLs.

---

## 3. Verified Facts vs. Assumptions & Unknowns

| Aspect | Verified Fact | Unknown / Clean-Room Boundary |
| :--- | :--- | :--- |
| Binary internals | `npApp.exe`, `GUM.exe`, `OKCDriver.dll`, `FiscalMnt.exe` exist and are invoked by scripts/configs | Exact internal wire protocols & proprietary binary formats |
| Credentials in reference | Reference configs contain plaintext/encrypted store passwords & AD service accounts | Excluded completely from `MeridianPOS`; replaced with PBKDF2/HMAC & env/secret injection |
| Fiscal Z-report schema | Observed XML tags in `Z000_*.xml` (`storeid`, `registerNo`, `Z_TUTARI`, `Z_KDV_TUTARI`, `KDVORANI_1..8`, `NAKIT`, `KREDI_KARTI`, `Z_NO`, `KUMULATIF_SATIS`) | Proprietary hardware-level serial framing to physical fiscal unit |

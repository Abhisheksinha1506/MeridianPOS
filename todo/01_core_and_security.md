# TODO 01: Core Infrastructure, Security & Reliability

**Reference Counterpart:** `Runasadmin.exe` + `AppList.xml`, `config.ini`, `log4net.dll`

## Current Status
- `StoreConfig`, `DatabaseManager` (SQLite WAL + `synchronous=FULL`), `AuditLogger`, `DBAuthManager`, and `AllowlistedCommandRunner` are implemented and tested.

## Remaining Tasks
- [x] **Secret Key Persistence:** Load `DBAuthManager` HMAC signing key from a `0600` secret file or `MERIDIAN_HMAC_SECRET` env var so tokens survive process restarts when needed.
- [x] **Rotating File Logs:** Add `RotatingFileHandler` (e.g., 5 MB x 12 files, inspired by `eftpos.cfg` / `log4net`) alongside stdout and SQLite `audit_logs`.
- [x] **Audit Log Retention:** Add scheduled pruning of `audit_logs` older than `LogHistoryDays` (default 180 days, inspired by `IDCTransferClient.exe.config`).
- [x] **SQLite Online Backup:** Implement `BackupManager` using `sqlite3.Connection.backup()` with configurable retention and restore verification (`PRAGMA integrity_check`).
- [x] **Config Validation:** Validate `store_default.ini` on startup and fail fast on invalid ports, non-integer minor units, or missing required directories.

## Acceptance Criteria
1. Backup + restore test recovers all users, shifts, sales, and invoice sequences intact.
2. Log rotation caps disk usage without losing recent audit events.

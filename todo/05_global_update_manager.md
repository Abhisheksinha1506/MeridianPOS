# TODO 05: Global Update Manager (OTA)

**Reference Counterpart:** `GUM/` (`GUM.exe`, `GumMonitoring.exe`, `GUM.xml`)

## Current Status
- `UpdateManager` supports applicability filtering (market, role, min/max image version), SHA-256 verification, atomic staging with `.bak` rollback, SQLite `update_ledger`, and XML ledger export.

## Remaining Tasks
- [x] **Signed Update Manifests:** Verify cryptographic signatures on update manifests before trusting package checksums.
- [x] **Jittered Background Poller:** Implement a background daemon thread using `poll_timeout_sec` and `poll_jitter_sec` from `store_default.ini` to avoid thundering-herd pulls.
- [x] **Reboot Window Coordination:** Defer `requires_reboot=True` updates until no shift is open on the terminal.

## Acceptance Criteria
1. Tampered manifests or checksums are rejected and logged to `update_ledger` as `bad_checksum`.
2. Reboot-requiring updates never interrupt an active open shift.

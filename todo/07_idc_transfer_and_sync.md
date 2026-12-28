# TODO 07: IDC Telemetry Transfer & Store Sync

**Reference Counterpart:** `Large_dump/IDCTransferClient/` + `Large_dump/Startup.ps1`

## Current Status
- `IDCTransferClient` queues JSON batches in SQLite `idc_queue` and delivers them over TCP to loopback `IDCTargetServer` with retry tracking.
- `BootSynchronizer` syncs local directories and uploads diagnostics.

## Remaining Tasks
- [x] **TLS + HMAC Authentication (Mandatory Before Multi-Device Use):**
  - Wrap `IDCTargetServer` and `IDCTransferClient` sockets in TLS (`ssl.SSLContext`).
  - Sign each JSON batch with HMAC-SHA256 using a per-terminal shared key and reject unauthenticated/tampered payloads.
- [x] **Wire `SaleService` -> `IDCTransferClient`:** Enqueue committed Phase 1 `sales` summaries into `idc_queue` (excluding any sensitive fields) and flush on a background thread with exponential backoff.
- [x] **Bi-Directional BO Sync:** Pull signed catalog/price updates from BO and push shift/Z-report summaries when online.

## Acceptance Criteria
1. Tampered TCP payloads or invalid HMACs are rejected by `IDCTargetServer`.
2. Offline sales queue locally and deliver in order without duplicates when connectivity returns.

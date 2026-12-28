# TODO 03: WayStation, Kitchen Routing (KDS) & Web UI

**Reference Counterpart:** `Large_dump/Newpos61/wayweb/` (`wayMain.js`, `wayWorkflow.js`, `wayAjax.js`)

## Current Status
- `WayStationServer` exposes `/health`, `/api/nodes`, `/api/nodes/heartbeat`, `/api/workflows/execute`, and a minimal HTML status page.
- Loopback-only (`127.0.0.1`, `localhost`, `::1`) is strictly enforced.

## Remaining Tasks
- [x] **TLS + Bearer Token Auth (Mandatory Before Multi-Device Use):**
  - Add `ssl.SSLContext` support (cert + key) to `WayStationServer`.
  - Require `Authorization: Bearer <SessionToken>` on `/api/*` endpoints and enforce RBAC (`401` / `403`).
- [x] **KDS / Kitchen Production (`PROD`) Routing:**
  - Push committed QSR orders to `KVS` (Kitchen Video System) and `ORB` (Order Ready Board) node queues.
  - Add bump-bar workflow (`BumpOrder`) to mark orders `preparing` -> `ready` -> `served`.
- [x] **Web Cashier & Manager Console (Later Phase):**
  - Serve a clean HTML/CSS/JS cashier order screen and manager dashboard (live node health, audit log filter, X/Z reports).

## Acceptance Criteria
1. Unauthenticated requests to `/api/*` return `401 Unauthorized`; insufficient roles return `403 Forbidden`.
2. Non-loopback bind is only allowed when TLS + Auth are explicitly enabled.

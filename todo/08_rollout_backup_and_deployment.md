# TODO 08: Rollout, Backup & Linux Deployment

**Reference Counterpart:** `Large_dump/YNOKC/MCD_Rollout.bat` + `Large_dump/Startup.ps1`

## Current Status
- `deploy/Dockerfile`, `deploy/meridian-waystation.service`, `pyproject.toml`, and `Makefile` are in place.

## Remaining Tasks
- [x] **Linux Rollout Script:** Create `deploy/install_linux.sh` to create a dedicated `meridian` system user, install the package, configure `/etc/meridian-pos/`, and enable systemd services. *(Run twice in a Debian container with systemd; not yet run on a real machine.)*
- [x] **Pre-Start Recovery Hook:** Run `PRAGMA integrity_check` and `SaleService.recover_incomplete_sales()` automatically on service startup. *(Checked with systemd in a Debian container, including a restart after `SIGKILL`.)*
- [x] **Linux CI / Container Verification:** Build and run the full `unittest` suite inside the `Dockerfile` on Linux. *(Runs in each image build; checked on arm64.)*
- [x] **Disaster Recovery Drill:** Script and test full DB backup, simulated corruption/loss, and restore verification.

## Acceptance Criteria
1. Clean `docker build` + `docker run` passes all unit/integration tests on Linux.
2. Systemd service recovers cleanly from an abrupt `SIGKILL` without losing committed sales or duplicating invoice numbers.

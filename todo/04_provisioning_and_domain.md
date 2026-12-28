# TODO 04: Device Provisioning & Domain Trust

**Reference Counterpart:** `McDonalds Provisioning Tool/` (`Plugins/`, `Profiles/`) + `McDonalds-EU/` (`Verify_trust.bat`, `GADJoin`)

## Current Status
- `DeviceProfile.from_json_file()`, `ProvisioningEngine`, 6 built-in plugins, `reboot.flag`, and `trust_status.txt` are implemented and tested.

## Remaining Tasks
- [x] **Linux OS Plugin Backends (Behind Dry-Run / Root Guards):** *(Tested with a simulated command runner; not yet run on real Linux.)*
  - `NetworkPlugin`: Apply static IP/DNS via `nmcli` or `netplan` on Linux when `--apply-os` is passed.
  - `DisplayPlugin`: Configure primary/secondary monitor geometry via `xrandr` / Wayland config.
  - `DomainTrustPlugin`: Verify Linux AD/SSSD/Kerberos trust via `realm list` / `adcli testjoin` and write `trust_status.txt`.
- [x] **Touch Panels:** Map each panel to its monitor (`xinput map-to-output`) and calibrate it (libinput matrix, udev rule). *(Not yet tried on a real panel.)*
- [x] **Additional Role Profiles:** Create JSON templates in `config/profiles/` for `KVS`, `ORB`, and `CSO` (self-order kiosk).
- [x] **Reboot-Resume Runner:** On startup, if `reboot.flag` exists, resume remaining provisioning tasks from the last incomplete step. *(Tested with a simulated command runner; not yet run on real Linux.)*

## Acceptance Criteria
1. Multi-step provisioning interrupted by a simulated reboot resumes cleanly without re-running completed steps.

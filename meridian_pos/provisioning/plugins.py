"""Provisioning plugin interface and built-in cross-platform plugins."""

from __future__ import annotations

import json
import os
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from .models import DeviceProfile, NetworkConfig
from .os_commands import OsCommands

SERVICE_NAME = "meridian-waystation.service"
WINDOWS_TASK_NAME = "MeridianWayStation"
REBOOT_FLAG = "reboot.flag"
BOOT_ID_FILE = Path("/proc/sys/kernel/random/boot_id")  # Linux only: changes at each boot.


def current_boot_id() -> str:
    """Return the ID of the current boot, or an empty string where the system has none."""
    return BOOT_ID_FILE.read_text(encoding="utf-8").strip() if BOOT_ID_FILE.is_file() else ""


@dataclass
class ProvisioningContext:
    """Mutable execution context shared across provisioning plugins."""

    profile: DeviceProfile
    work_dir: Path
    os: OsCommands = field(default_factory=OsCommands)
    reboot_required: bool = False
    reboot_reason: str = ""
    applied_settings: dict[str, str] = field(default_factory=dict)

    def request_reboot(self, reason: str) -> None:
        """Mark that a reboot is needed and persist a reboot.flag marker."""
        self.reboot_required = True
        self.reboot_reason = reason
        self.work_dir.mkdir(parents=True, exist_ok=True)
        (self.work_dir / REBOOT_FLAG).write_text(f"{reason}\n{current_boot_id()}\n", encoding="utf-8")


class ProvisioningPlugin(ABC):
    """Abstract base class for modular provisioning plugins."""

    name: str

    @abstractmethod
    def apply(self, ctx: ProvisioningContext) -> str:
        """Execute plugin logic and return a human-readable summary."""


class NetworkPlugin(ProvisioningPlugin):
    """Sets the address with NetworkManager or, if it is missing, netplan. Undoes a failed change."""

    name = "network"

    def apply(self, ctx: ProvisioningContext) -> str:
        network = ctx.profile.network
        network.validate()
        ctx.applied_settings["ip_address"] = network.ip_address
        ctx.applied_settings["subnet_mask"] = network.subnet_mask
        if ctx.os.is_windows:
            return self._apply_windows(ctx, network)
        connection = f"meridian-{network.interface_name}"
        settings = ["ipv4.method", "auto"]
        if not network.dhcp:
            settings = [
                "ipv4.method", "manual",
                "ipv4.addresses", f"{network.ip_address}/{network.prefix_length}",
                "ipv4.gateway", network.gateway,
                "ipv4.dns", ",".join(network.dns_servers),
            ]  # fmt: skip
        modify = ["nmcli", "connection", "modify", connection, *settings]
        if not ctx.os.apply:
            return f"Dry run, nothing changed. Would run: {' '.join(modify)}"
        if ctx.os.has("nmcli"):
            self._apply_nmcli(ctx.os, connection, network.interface_name, modify)
        elif ctx.os.has("netplan"):
            self._apply_netplan(ctx.os, network)
        else:
            raise RuntimeError("Neither nmcli nor netplan is installed.")
        return f"Configured {network.interface_name} ({'DHCP' if network.dhcp else network.ip_address})"

    @staticmethod
    def _apply_windows(ctx: ProvisioningContext, network: NetworkConfig) -> str:
        if network.dhcp:
            cmds = [
                ["netsh", "interface", "ip", "set", "address", f"name={network.interface_name}", "source=dhcp"],
                ["netsh", "interface", "ip", "set", "dns", f"name={network.interface_name}", "source=dhcp"],
            ]
        else:
            cmds = [
                [
                    "netsh", "interface", "ip", "set", "address",
                    f"name={network.interface_name}", "source=static",
                    f"addr={network.ip_address}", f"mask={network.subnet_mask}", f"gateway={network.gateway}",
                ],
                [
                    "netsh", "interface", "ip", "set", "dns",
                    f"name={network.interface_name}", "source=static", f"addr={network.dns_servers[0]}",
                ],
            ]
            for idx, dns in enumerate(network.dns_servers[1:], start=2):
                cmds.append(
                    ["netsh", "interface", "ip", "add", "dns", f"name={network.interface_name}", f"addr={dns}", f"index={idx}"]
                )
        if not ctx.os.apply:
            return f"Dry run, nothing changed. Would run: {'; '.join(' '.join(c) for c in cmds)}"
        if not ctx.os.has("netsh"):
            raise RuntimeError("netsh is not installed.")
        for cmd in cmds:
            ctx.os.run(*cmd)
        return f"Configured {network.interface_name} ({'DHCP' if network.dhcp else network.ip_address})"

    @staticmethod
    def _apply_nmcli(commands: OsCommands, connection: str, interface: str, modify: list[str]) -> None:
        existed = commands.succeeds("nmcli", "connection", "show", connection)
        if not existed:
            commands.run(
                "nmcli", "connection", "add", "type", "ethernet", "ifname", interface, "con-name", connection
            )
        try:
            commands.run(*modify)
            commands.run("nmcli", "connection", "up", connection)
        except RuntimeError:
            if not existed:  # NetworkManager then goes back to the earlier connection.
                commands.succeeds("nmcli", "connection", "delete", connection)
            raise

    @staticmethod
    def _apply_netplan(commands: OsCommands, network: NetworkConfig) -> None:
        interface: dict[str, object] = {"dhcp4": network.dhcp}
        if not network.dhcp:
            interface["addresses"] = [f"{network.ip_address}/{network.prefix_length}"]
            interface["routes"] = [{"to": "default", "via": network.gateway}]
            interface["nameservers"] = {"addresses": network.dns_servers}
        lines = ["network:", "  version: 2", "  ethernets:", f"    {network.interface_name}:"]
        # JSON values are valid YAML, so names and addresses need no extra quoting rules.
        lines += [f"      {key}: {json.dumps(value)}" for key, value in interface.items()]
        target = commands.netplan_dir / "90-meridian.yaml"
        previous = target.read_text(encoding="utf-8") if target.exists() else None
        _write_private(target, "\n".join(lines) + "\n")
        try:
            commands.run("netplan", "generate")
            commands.run("netplan", "apply")
        except RuntimeError:
            if previous is None:
                target.unlink()
            else:
                _write_private(target, previous)
            commands.succeeds("netplan", "apply")
            raise


def _write_private(path: Path, text: str) -> None:
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(text, encoding="utf-8")


class DisplayPlugin(ProvisioningPlugin):
    """Sets the monitor layout with xrandr and maps each touch panel to its monitor with xinput.

    Display names are xrandr output names, such as HDMI-1. X forgets both settings when it restarts.
    A Wayland session gets a kanshi configuration file in the work folder instead, and no touch mapping.
    """

    name = "display"

    def apply(self, ctx: ProvisioningContext) -> str:
        displays = ctx.profile.displays
        if not displays:
            return "No display overrides configured"
        summary = ", ".join(f"{d.name}:{d.width}x{d.height}" for d in displays)
        ctx.applied_settings["displays"] = summary
        if ctx.os.is_windows:
            target = ctx.work_dir / "display_layout.json"
            if not ctx.os.apply:
                return f"Dry run, nothing changed. Would write Windows display layout to {target}: {summary}"
            ctx.work_dir.mkdir(parents=True, exist_ok=True)
            payload = [
                {
                    "name": d.name,
                    "width": d.width,
                    "height": d.height,
                    "offset_x": d.offset_x,
                    "offset_y": d.offset_y,
                    "is_primary": d.is_primary,
                    "touch_device": d.touch_device,
                }
                for d in displays
            ]
            target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            return f"Wrote Windows display layout to {target}: {summary}"
        command = ["xrandr"]
        for d in displays:
            command += ["--output", d.name, "--mode", f"{d.width}x{d.height}", "--pos", f"{d.offset_x}x{d.offset_y}"]
            command += ["--primary"] if d.is_primary else []
        mappings = [["xinput", "map-to-output", d.touch_device, d.name] for d in displays if d.touch_device]
        if not ctx.os.apply:
            return f"Dry run, nothing changed. Would run: {'; '.join(map(shlex.join, [command, *mappings]))}"
        if os.getenv("WAYLAND_DISPLAY"):
            outputs = [f"  output {d.name} mode {d.width}x{d.height} position {d.offset_x},{d.offset_y}" for d in displays]
            ctx.work_dir.mkdir(parents=True, exist_ok=True)
            target = ctx.work_dir / "kanshi.conf"
            target.write_text("\n".join(["profile meridian {", *outputs, "}"]) + "\n", encoding="utf-8")
            note = ". Touch is NOT mapped: set map_to_output in the compositor's input settings" if mappings else ""
            return f"Wrote {target}; load it with kanshi{note}"
        ctx.os.run(*command)
        if mappings and not ctx.os.has("xinput"):
            raise RuntimeError("The displays are set, but touch is not mapped: xinput is not installed.")
        for mapping in mappings:
            ctx.os.run(*mapping)
        touch = f"; mapped {len(mappings)} touch panel(s)" if mappings else ""
        return f"Configured {len(displays)} display(s): {summary}{touch}"


class IdentityPlugin(ProvisioningPlugin):
    name = "identity"

    def apply(self, ctx: ProvisioningContext) -> str:
        tid = ctx.profile.terminal_id
        ctx.applied_settings["terminal_id"] = tid
        return f"Assigned terminal identity {tid}"


class DomainTrustPlugin(ProvisioningPlugin):
    """Checks an existing domain membership. It does not join the machine to a domain."""

    name = "domain_trust"

    def apply(self, ctx: ProvisioningContext) -> str:
        dom = ctx.profile.domain
        if not dom or not dom.enabled:
            return "Domain join disabled; operating in workgroup mode"
        if not dom.domain_name or not dom.organizational_unit:
            raise ValueError("Domain name and OU must be specified when domain join is enabled.")
        ctx.applied_settings["domain"] = dom.domain_name
        if not ctx.os.apply:
            self._write_status(ctx, "TRUST_NOT_CHECKED")
            ctx.request_reboot(f"Domain settings recorded for {dom.domain_name}")
            return f"Dry run, trust for {dom.domain_name} was not checked"
        try:
            if ctx.os.is_windows:
                ctx.os.run("nltest", f"/sc_verify:{dom.domain_name}")
            else:
                joined = [
                    line.split(":", 1)[1].strip().lower()
                    for line in ctx.os.run("realm", "list").splitlines()
                    if line.strip().startswith("domain-name:")
                ]
                if dom.domain_name.lower() not in joined:
                    raise RuntimeError(f"This machine is not joined to {dom.domain_name}.")
                ctx.os.run("adcli", "testjoin", f"--domain={dom.domain_name}")
        except (RuntimeError, OSError):
            self._write_status(ctx, "TRUST_FAILED")
            raise
        self._write_status(ctx, "TRUST_VERIFIED")
        ctx.request_reboot(f"Domain trust verified for {dom.domain_name}")
        return f"Verified domain trust for {dom.domain_name}"

    @staticmethod
    def _write_status(ctx: ProvisioningContext, status: str) -> None:
        dom = ctx.profile.domain
        ctx.work_dir.mkdir(parents=True, exist_ok=True)
        (ctx.work_dir / "trust_status.txt").write_text(
            f"{status} domain={dom.domain_name} ou={dom.organizational_unit}\n", encoding="utf-8"
        )


class SecurityPolicyPlugin(ProvisioningPlugin):
    name = "security_policy"

    def apply(self, ctx: ProvisioningContext) -> str:
        ctx.applied_settings["kiosk_shell"] = "requested"
        return "Recorded the kiosk policy; the operating system must enforce it"


class ServiceOrchestrationPlugin(ProvisioningPlugin):
    name = "services"

    def apply(self, ctx: ProvisioningContext) -> str:
        if ctx.os.is_windows:
            if not ctx.os.apply:
                return f"Dry run, {WINDOWS_TASK_NAME} was not checked"
            ctx.os.run("schtasks", "/Query", "/TN", WINDOWS_TASK_NAME)
            ctx.applied_settings["services_state"] = "enabled"
            return f"{WINDOWS_TASK_NAME} is registered"
        if not ctx.os.apply:
            return f"Dry run, {SERVICE_NAME} was not checked"
        ctx.os.run("systemctl", "is-enabled", SERVICE_NAME)
        ctx.applied_settings["services_state"] = "enabled"
        return f"{SERVICE_NAME} is enabled"

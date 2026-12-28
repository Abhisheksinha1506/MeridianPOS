"""Declarative data models for terminal provisioning profiles."""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# These names become command arguments, so they must not start with "-" or contain other characters.
_INTERFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,14}")
_OUTPUT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# No quotes, wildcards, or control characters: the name is also written into a udev rule.
_TOUCH_DEVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:,()/+-]{0,99}")
_ORGANIZATIONAL_UNIT = re.compile(r"[^\x00-\x1f\x7f]{0,1024}")  # One line: it is written into a status file.
_DOMAIN = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+")


def _check_name(pattern: re.Pattern[str], value: str, what: str) -> None:
    if not pattern.fullmatch(value):
        raise ValueError(f"The {what} {value!r} is not valid.")


def check_touch_device(name: str) -> None:
    """Raise ValueError if a touch device name is not safe in commands and udev rules."""
    _check_name(_TOUCH_DEVICE, name, "touch device")


@dataclass(frozen=True)
class NetworkConfig:
    """Static or DHCP network interface configuration."""

    interface_name: str
    dhcp: bool
    ip_address: str
    subnet_mask: str
    gateway: str
    dns_primary: str
    dns_secondary: str = ""

    @property
    def prefix_length(self) -> int:
        return ipaddress.IPv4Network(f"0.0.0.0/{self.subnet_mask}").prefixlen

    @property
    def dns_servers(self) -> list[str]:
        return [server for server in (self.dns_primary, self.dns_secondary) if server]

    def validate(self) -> None:
        """Validate IPv4 addresses when static networking is enabled."""
        if not self.dhcp:
            ipaddress.IPv4Address(self.ip_address)
            ipaddress.IPv4Address(self.subnet_mask)
            ipaddress.IPv4Address(self.gateway)
            for server in self.dns_servers:
                ipaddress.IPv4Address(server)


@dataclass(frozen=True)
class DisplayConfig:
    """Monitor geometry and primary-display configuration.

    touch_device is the xinput name of the monitor's touch panel, or empty if it has none.
    """

    name: str
    width: int
    height: int
    offset_x: int = 0
    offset_y: int = 0
    is_primary: bool = False
    touch_device: str = ""


@dataclass(frozen=True)
class DomainJoinConfig:
    """Directory service join and trust verification settings."""

    enabled: bool
    domain_name: str
    organizational_unit: str


@dataclass(frozen=True)
class ProvisioningTask:
    """Ordered plugin execution step."""

    order: int
    plugin: str
    critical: bool = True


@dataclass(frozen=True)
class DeviceProfile:
    """Complete declarative provisioning profile for a store device."""

    profile_name: str
    store_id: str
    market: str
    device_role: str
    device_number: str
    network: NetworkConfig
    displays: list[DisplayConfig] = field(default_factory=list)
    domain: DomainJoinConfig | None = None
    tasks: list[ProvisioningTask] = field(default_factory=list)

    @property
    def terminal_id(self) -> str:
        return f"{self.market}{self.store_id}-{self.device_role}{self.device_number}"

    @classmethod
    def from_json_file(cls, path: str | Path) -> "DeviceProfile":
        """Load and parse a JSON provisioning profile."""
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DeviceProfile":
        """Build a profile and check every name that is used in OS commands."""
        net = NetworkConfig(**raw["network"])
        displays = [DisplayConfig(**d) for d in raw.get("displays", [])]
        dom_raw = raw.get("domain")
        domain = DomainJoinConfig(**dom_raw) if dom_raw else None
        _check_name(_INTERFACE, net.interface_name, "network interface")
        for display in displays:
            _check_name(_OUTPUT, display.name, "display output")
            if display.touch_device:
                check_touch_device(display.touch_device)
        if domain and domain.enabled:
            _check_name(_DOMAIN, domain.domain_name, "domain")
            _check_name(_ORGANIZATIONAL_UNIT, domain.organizational_unit, "organizational unit")
        tasks = sorted(
            [ProvisioningTask(**t) for t in raw.get("tasks", [])],
            key=lambda t: t.order,
        )
        return cls(
            profile_name=raw["profile_name"],
            store_id=raw["store_id"],
            market=raw["market"],
            device_role=raw["device_role"],
            device_number=raw["device_number"],
            network=net,
            displays=displays,
            domain=domain,
            tasks=tasks,
        )

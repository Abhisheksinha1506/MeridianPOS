"""Hierarchical configuration management and store/terminal identity resolution."""

from __future__ import annotations

import configparser
import ipaddress
import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class StoreConfig:
    """Resolved runtime configuration for a store terminal."""

    store_id: str
    market: str
    timezone: str
    language: str
    device_role: str
    device_number: str
    ip_address: str
    subnet_mask: str
    backoffice_last_octet: int
    idc_target_host: str
    idc_target_port: int
    hw_model: str
    image_version: str
    poll_timeout_sec: int
    poll_jitter_sec: int
    default_opening_float_paise: int = 0
    log_dir: str = "data/logs"
    backup_dir: str = "data/backups"
    backup_keep: int = 14
    log_history_days: int = 180
    idc_tls: bool = False
    idc_ca_file: str = ""
    idc_key_file: str = ""
    manifest_key_file: str = "data/manifest.key"
    update_source_dir: str = ""
    update_staging_dir: str = "data/updates"
    receipt_header: str = ""
    country: str = ""
    business_name: str = ""
    tax_id: str = ""
    store_address: str = ""
    state_code: str = ""
    printer_mode: str = "simulated"
    printer_host: str = "127.0.0.1"
    printer_port: int = 9100
    printer_device: str = "/dev/usb/lp0"
    printer_paper_mm: int = 80
    payment_mode: str = "manual"

    @property
    def resolved_country(self) -> str:
        """Country code for localization (from [store] country, or market)."""
        return (self.country or self.market or "IN").upper()

    @property
    def default_country_fields(self) -> dict[str, str]:
        """Non-empty country-specific fields configured in INI."""
        raw = {
            "business_name": self.business_name,
            "tax_id": self.tax_id,
            "address": self.store_address,
            "state_code": self.state_code,
        }
        return {k: v for k, v in raw.items() if v}

    @property
    def terminal_id(self) -> str:
        """Canonical terminal identifier (e.g., IN00101-POS01)."""
        return f"{self.market}{self.store_id}-{self.device_role}{self.device_number}"

    @property
    def backoffice_ip(self) -> str:
        """Computed Back-Office server IP from terminal IP and last octet."""
        return resolve_backoffice_ip(self.ip_address, self.backoffice_last_octet)


def resolve_backoffice_ip(terminal_ip: str, last_octet: int) -> str:
    """Compute the Back-Office server IPv4 address by replacing the last octet."""
    addr = ipaddress.IPv4Address(terminal_ip)
    if not (1 <= last_octet <= 254):
        raise ValueError(f"Invalid last octet for Back-Office IP: {last_octet}")
    octets = str(addr).split(".")
    octets[-1] = str(last_octet)
    return ".".join(octets)


def _validate(config: StoreConfig) -> None:
    """Raise one ValueError that lists every invalid setting."""
    problems: list[str] = []
    for name in ("store_id", "market", "device_role", "device_number"):
        if not getattr(config, name).isalnum():
            problems.append(f"{name} must contain only letters and digits")
    for name in ("ip_address", "subnet_mask"):
        try:
            ipaddress.IPv4Address(getattr(config, name))
        except ValueError:
            problems.append(f"{name} is not an IPv4 address")
    try:
        ZoneInfo(config.timezone)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        problems.append(f"timezone '{config.timezone}' is unknown")
    if not 1 <= config.backoffice_last_octet <= 254:
        problems.append("backoffice_last_octet must be 1 to 254")
    if not 1 <= config.idc_target_port <= 65535:
        problems.append("idc_target_port must be 1 to 65535")
    for name, minimum in (
        ("poll_timeout_sec", 1),
        ("poll_jitter_sec", 0),
        ("default_opening_float_paise", 0),
        ("backup_keep", 1),
        ("log_history_days", 1),
    ):
        if getattr(config, name) < minimum:
            problems.append(f"{name} must be at least {minimum}")
    for name in ("log_dir", "backup_dir"):
        path = Path(getattr(config, name))
        if path.exists() and not path.is_dir():
            problems.append(f"{name} '{path}' is not a directory")
    if not 1 <= config.printer_port <= 65535:
        problems.append("printer_port must be 1 to 65535")
    if config.printer_mode not in {"simulated", "tcp", "device_file"}:
        problems.append("printer_mode must be 'simulated', 'tcp', or 'device_file'")
    if config.payment_mode not in {"manual", "simulated"}:
        problems.append("payment_mode must be 'manual' or 'simulated'")
    if config.printer_paper_mm not in {58, 80}:
        problems.append("printer_paper_mm must be 58 or 80")
    if problems:
        raise ValueError("Invalid configuration: " + "; ".join(problems))


def load_store_config(config_path: str | Path) -> StoreConfig:
    """Load and validate store configuration from an INI file with optional environment overrides.

    Raises FileNotFoundError if the file is missing and ValueError if a setting is invalid.
    """
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    parser = configparser.ConfigParser()
    try:
        # Accepts the byte-order mark that Notepad and PowerShell 5.1 can write.
        parser.read(path, encoding="utf-8-sig")
    except configparser.Error as exc:
        raise ValueError(f"Invalid configuration: {exc}") from exc
    if parser.has_section("receipt") and set(parser.options("receipt")) - {"header"}:
        raise ValueError("Invalid configuration: [receipt] holds only 'header'; indent each of its lines")

    config = StoreConfig(
        store_id=os.getenv("MERIDIAN_STORE_ID", parser.get("store", "store_id", fallback="00000")),
        market=os.getenv("MERIDIAN_MARKET", parser.get("store", "market", fallback="US")),
        timezone=parser.get("store", "timezone", fallback="UTC"),
        language=parser.get("store", "language", fallback="en-US"),
        device_role=os.getenv("MERIDIAN_DEVICE_ROLE", parser.get("terminal", "device_role", fallback="POS")),
        device_number=os.getenv("MERIDIAN_DEVICE_NUMBER", parser.get("terminal", "device_number", fallback="01")),
        ip_address=os.getenv("MERIDIAN_IP_ADDRESS", parser.get("terminal", "ip_address", fallback="127.0.0.1")),
        subnet_mask=parser.get("network", "subnet_mask", fallback="255.255.255.0"),
        backoffice_last_octet=parser.getint("network", "backoffice_last_octet", fallback=10),
        idc_target_host=parser.get("network", "idc_target_host", fallback="127.0.0.1"),
        idc_target_port=parser.getint("network", "idc_target_port", fallback=8888),
        hw_model=parser.get("terminal", "hw_model", fallback="100"),
        image_version=parser.get("terminal", "image_version", fallback="1.0.0"),
        poll_timeout_sec=parser.getint("updates", "poll_timeout_sec", fallback=1200),
        poll_jitter_sec=parser.getint("updates", "poll_jitter_sec", fallback=600),
        default_opening_float_paise=parser.getint("register", "default_opening_float_paise", fallback=0),
        log_dir=parser.get("storage", "log_dir", fallback="data/logs"),
        backup_dir=parser.get("storage", "backup_dir", fallback="data/backups"),
        backup_keep=parser.getint("storage", "backup_keep", fallback=14),
        log_history_days=parser.getint("storage", "log_history_days", fallback=180),
        idc_tls=parser.getboolean("network", "idc_tls", fallback=False),
        idc_ca_file=parser.get("network", "idc_ca_file", fallback=""),
        idc_key_file=parser.get("network", "idc_key_file", fallback=""),
        update_source_dir=parser.get("updates", "source_dir", fallback=""),
        update_staging_dir=parser.get("updates", "staging_dir", fallback="data/updates"),
        manifest_key_file=parser.get("security", "manifest_key_file", fallback="data/manifest.key"),
        # raw keeps a percent sign, as in "100% Veg".
        receipt_header=parser.get("receipt", "header", fallback="", raw=True).strip(),
        country=os.getenv("MERIDIAN_COUNTRY", parser.get("store", "country", fallback="")),
        business_name=parser.get("store", "business_name", fallback="").strip(),
        tax_id=parser.get("store", "tax_id", fallback="").strip(),
        store_address=parser.get("store", "address", fallback="").strip(),
        state_code=parser.get("store", "state_code", fallback="").strip(),
        printer_mode=os.getenv("MERIDIAN_PRINTER_MODE", parser.get("peripherals", "printer_mode", fallback="simulated")).strip().lower(),
        printer_host=parser.get("peripherals", "printer_host", fallback="127.0.0.1").strip(),
        printer_port=parser.getint("peripherals", "printer_port", fallback=9100),
        printer_device=parser.get("peripherals", "printer_device", fallback="/dev/usb/lp0").strip(),
        printer_paper_mm=parser.getint("peripherals", "printer_paper_mm", fallback=80),
        payment_mode=os.getenv("MERIDIAN_PAYMENT_MODE", parser.get("peripherals", "payment_mode", fallback="manual")).strip().lower(),
    )
    _validate(config)
    return config

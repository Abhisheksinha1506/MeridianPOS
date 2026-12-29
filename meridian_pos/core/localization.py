"""Country localization profiles: currency, tax system, financial year, tenders, and required store fields."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from .database import DatabaseManager

APP_STATE_KEY = "store_localization"
GST_INTERSTATE = "igst"
ROUND_TO_RUPEE = "rupee"


@dataclass(frozen=True)
class CountryField:
    """One country-specific store field shown in setup/manager forms and printed on receipts."""

    key: str
    label: str
    required: bool = False
    placeholder: str = ""
    pattern: str = ""
    max_length: int = 120
    choices: tuple[tuple[str, str], ...] = ()  # (value, label); the empty value is the default.


@dataclass(frozen=True)
class CountryProfile:
    """Complete localization rules for a supported country or region."""

    code: str
    name: str
    currency_code: str
    currency_symbol: str
    minor_unit_name: str
    tax_system: str  # "split_gst" (CGST+SGST) or "single" (VAT / Sales Tax)
    tax_name: str
    tax_components: tuple[str, ...]
    fy_start_month: int
    default_timezone: str
    default_language: str
    tenders: tuple[str, ...]
    fields: tuple[CountryField, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "currency_code": self.currency_code,
            "currency_symbol": self.currency_symbol,
            "minor_unit_name": self.minor_unit_name,
            "tax_system": self.tax_system,
            "tax_name": self.tax_name,
            "tax_components": list(self.tax_components),
            "fy_start_month": self.fy_start_month,
            "default_timezone": self.default_timezone,
            "default_language": self.default_language,
            "tenders": list(self.tenders),
            "fields": [asdict(f) for f in self.fields],
        }


COUNTRY_PROFILES: dict[str, CountryProfile] = {
    "IN": CountryProfile(
        code="IN",
        name="India",
        currency_code="INR",
        currency_symbol="₹",
        minor_unit_name="paise",
        tax_system="split_gst",
        tax_name="GST",
        tax_components=("CGST", "SGST"),
        fy_start_month=4,
        default_timezone="Asia/Kolkata",
        default_language="en-IN",
        tenders=("cash", "card", "upi", "meal_voucher"),
        fields=(
            CountryField("business_name", "Legal / Trade Name", required=True, placeholder="Meridian Foods Pvt Ltd"),
            CountryField(
                "tax_id",
                "GSTIN",
                required=False,
                placeholder="29ABCDE1234F1Z5",
                pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
                max_length=15,
            ),
            CountryField("address", "Store Address & PIN Code", required=False, placeholder="12 MG Road, Bengaluru 560001"),
            CountryField(
                "upi_id",
                "UPI ID for payment QR codes",
                placeholder="yourshop@bank",
                pattern=r"^[A-Za-z0-9._-]{2,64}@[A-Za-z][A-Za-z0-9]{1,63}$",
                max_length=128,
            ),
            CountryField(
                "gst_supply", "GST on sales", choices=(("", "CGST + SGST (within the state)"), (GST_INTERSTATE, "IGST (between states)"))
            ),
            CountryField("round_off", "Round totals", choices=(("", "Off"), (ROUND_TO_RUPEE, "To the nearest ₹1"))),
        ),
    ),
    "US": CountryProfile(
        code="US",
        name="United States",
        currency_code="USD",
        currency_symbol="$",
        minor_unit_name="cents",
        tax_system="single",
        tax_name="Sales Tax",
        tax_components=("Sales Tax",),
        fy_start_month=1,
        default_timezone="America/New_York",
        default_language="en-US",
        tenders=("cash", "card", "meal_voucher"),
        fields=(
            CountryField("business_name", "Business Name", required=True, placeholder="Meridian Burgers LLC"),
            CountryField(
                "tax_id",
                "EIN / State Tax ID",
                required=False,
                placeholder="12-3456789",
                max_length=32,
            ),
            CountryField("state_code", "State", required=False, placeholder="NY", pattern=r"^[A-Z]{2}$", max_length=2),
            CountryField("address", "Store Address & ZIP", required=False, placeholder="100 Main St, New York, NY 10001"),
        ),
    ),
    "GB": CountryProfile(
        code="GB",
        name="United Kingdom",
        currency_code="GBP",
        currency_symbol="£",
        minor_unit_name="pence",
        tax_system="single",
        tax_name="VAT",
        tax_components=("VAT",),
        fy_start_month=4,
        default_timezone="Europe/London",
        default_language="en-GB",
        tenders=("cash", "card", "meal_voucher"),
        fields=(
            CountryField("business_name", "Business Name", required=True, placeholder="Meridian Kitchen Ltd"),
            CountryField(
                "tax_id",
                "VAT Registration Number",
                required=False,
                placeholder="GB123456789",
                pattern=r"^(GB)?[0-9]{9}([0-9]{3})?$",
                max_length=14,
            ),
            CountryField("address", "Store Address & Postcode", required=False, placeholder="10 High St, London SW1A 1AA"),
        ),
    ),
    "EU": CountryProfile(
        code="EU",
        name="European Union",
        currency_code="EUR",
        currency_symbol="€",
        minor_unit_name="cents",
        tax_system="single",
        tax_name="VAT",
        tax_components=("VAT",),
        fy_start_month=1,
        default_timezone="Europe/Berlin",
        default_language="en-IE",
        tenders=("cash", "card", "meal_voucher"),
        fields=(
            CountryField("business_name", "Company / Store Name", required=True, placeholder="Meridian Bistro GmbH"),
            CountryField(
                "tax_id",
                "EU VAT ID",
                required=False,
                placeholder="DE123456789",
                pattern=r"^[A-Z]{2}[A-Z0-9]{2,12}$",
                max_length=16,
            ),
            CountryField("address", "Store Address & Postal Code", required=False, placeholder="Friedrichstr 10, 10117 Berlin"),
        ),
    ),
}


def get_country_profile(code: str) -> CountryProfile:
    """Return the CountryProfile for a 2-letter code, raising ValueError if unsupported."""
    normalized = (code or "").strip().upper()
    if normalized not in COUNTRY_PROFILES:
        supported = ", ".join(sorted(COUNTRY_PROFILES))
        raise ValueError(f"Unsupported country '{code}'. Choose one of: {supported}.")
    return COUNTRY_PROFILES[normalized]


def format_money(minor_units: int, currency_code: str = "INR") -> str:
    """Format integer minor units as '<CODE> <decimal>' without using floats."""
    d = (Decimal(minor_units) / Decimal(100)).quantize(Decimal("0.01"))
    return f"{currency_code} {d}"


def financial_year_for_date(business_date: str, fy_start_month: int = 4) -> str:
    """Compute financial year label for a business date.

    For fy_start_month == 1 (Jan-Dec), returns e.g. 'FY2026'.
    For fy_start_month > 1 (e.g. Apr-Mar), returns e.g. 'FY26-27'.
    """
    d = date.fromisoformat(business_date)
    if fy_start_month == 1:
        return f"FY{d.year}"
    start_year = d.year if d.month >= fy_start_month else d.year - 1
    end_year = start_year + 1
    return f"FY{start_year % 100:02d}-{end_year % 100:02d}"


def validate_country_fields(profile: CountryProfile, raw_values: dict[str, Any]) -> dict[str, str]:
    """Validate and normalize country-specific store fields against the profile's schema."""
    cleaned: dict[str, str] = {}
    allowed_keys = {f.key: f for f in profile.fields}
    for key in raw_values:
        if key not in allowed_keys:
            raise ValueError(f"Unknown field '{key}' for {profile.name}.")
    for spec in profile.fields:
        raw = raw_values.get(spec.key, "")
        value = str(raw).strip() if raw is not None else ""
        if len(value) > spec.max_length:
            raise ValueError(f"{spec.label} must be at most {spec.max_length} characters.")
        if spec.required and not value:
            raise ValueError(f"{spec.label} is required for {profile.name}.")
        if value and spec.choices and value not in dict(spec.choices):
            options = ", ".join(option for option, _ in spec.choices if option)
            raise ValueError(f"{spec.label} must be empty or one of: {options}.")
        if value and spec.pattern and not re.fullmatch(spec.pattern, value):
            raise ValueError(f"{spec.label} format is invalid (example: {spec.placeholder}).")
        if value:
            cleaned[spec.key] = value
    return cleaned


def build_receipt_header(profile: CountryProfile, fields: dict[str, str], fallback_header: str = "") -> str:
    """Build a multi-line receipt header from country fields, or return fallback_header."""
    lines: list[str] = []
    if fields.get("business_name"):
        lines.append(fields["business_name"])
    if fields.get("address"):
        lines.append(fields["address"])
    elif fields.get("state_code"):
        lines.append(fields["state_code"])
    if fields.get("tax_id"):
        tax_field = next((f for f in profile.fields if f.key == "tax_id"), None)
        label = tax_field.label if tax_field else "Tax ID"
        lines.append(f"{label}: {fields['tax_id']}")
    return "\n".join(lines) if lines else fallback_header


@dataclass(frozen=True)
class StoreLocalization:
    """Resolved country profile and user-supplied store fields."""

    profile: CountryProfile
    fields: dict[str, str]

    @property
    def country_code(self) -> str:
        return self.profile.code

    @property
    def tax_system(self) -> str:
        """Tax rules for new sales: "split_gst", "igst", or "single"."""
        if self.fields.get("gst_supply") == GST_INTERSTATE:
            return "igst"
        return self.profile.tax_system

    @property
    def upi_id(self) -> str:
        """UPI ID that receives QR payments, or an empty text."""
        return self.fields.get("upi_id", "")

    @property
    def round_off(self) -> bool:
        """Whether sale totals are rounded to a whole currency unit."""
        return self.fields.get("round_off") == ROUND_TO_RUPEE

    def to_dict(self) -> dict[str, Any]:
        return {
            "country": self.profile.code,
            "profile": self.profile.to_dict(),
            "fields": dict(self.fields),
        }


class LocalizationService:
    """Persists and resolves the store's selected country and country-specific fields."""

    def __init__(self, db: DatabaseManager, default_country: str = "IN", default_fields: dict[str, str] | None = None) -> None:
        self._db = db
        self._default_country = default_country if default_country.upper() in COUNTRY_PROFILES else "IN"
        self._default_fields = dict(default_fields or {})

    def current(self) -> StoreLocalization:
        """Return the active StoreLocalization from SQLite app_state, falling back to config defaults."""
        with self._db.transaction() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (APP_STATE_KEY,)).fetchone()
        return self._resolve(row)

    def _resolve(self, row: sqlite3.Row | None) -> StoreLocalization:
        if row:
            data = json.loads(row["value"])
            profile = get_country_profile(data.get("country", self._default_country))
            fields = {str(k): str(v) for k, v in data.get("fields", {}).items() if v}
            return StoreLocalization(profile=profile, fields=fields)
        profile = get_country_profile(self._default_country)
        return StoreLocalization(profile=profile, fields=dict(self._default_fields))

    def configure(self, country_code: str, fields: dict[str, Any]) -> StoreLocalization:
        """Validate and save the selected country and its required fields into SQLite."""
        profile = get_country_profile(country_code)
        cleaned = validate_country_fields(profile, fields)
        payload = json.dumps({"country": profile.code, "fields": cleaned})
        with self._db.transaction(immediate=True) as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (APP_STATE_KEY,)).fetchone()
            current = self._resolve(row)
            new = StoreLocalization(profile=profile, fields=cleaned)
            changed = ""
            if profile.code != current.country_code:
                changed = "country"
            elif (new.tax_system, new.round_off) != (current.tax_system, current.round_off):
                changed = "tax or rounding"
            if changed:  # One Z-report must not mix two sets of rules.
                if conn.execute("SELECT 1 FROM shifts WHERE status = 'open' LIMIT 1").fetchone():
                    raise RuntimeError(f"Cannot change {changed} while a shift is open. Close the shift first.")
                unclosed = conn.execute(
                    "SELECT business_date FROM sales WHERE status = 'committed' "
                    "EXCEPT SELECT business_date FROM fiscal_z_reports LIMIT 1"
                ).fetchone()
                if unclosed:
                    raise RuntimeError(
                        f"Cannot change {changed} before End-of-Day Z-report for {unclosed['business_date']}."
                    )
            conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)", (APP_STATE_KEY, payload))
        return new

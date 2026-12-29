"""Product catalog with modifiers and combo meals."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from ..core.database import DatabaseManager

MAX_GST_RATE_BPS = 10_000
_CODE = re.compile(r"[A-Za-z0-9_-]{1,32}")


@dataclass(frozen=True)
class Modifier:
    """Optional change to a product, such as extra cheese. The price change may be negative."""

    modifier_id: str
    name: str
    price_delta_paise: int


@dataclass(frozen=True)
class Component:
    """Product and quantity contained in one combo meal."""

    sku: str
    name: str
    quantity: int


@dataclass(frozen=True)
class Product:
    """Catalog item with integer paise price and GST rate in basis points (100 bps = 1%).

    A combo meal is a product with components. It is sold at its own price and GST rate.
    """

    sku: str
    name: str
    unit_price_paise: int
    gst_rate_bps: int
    active: bool = True
    modifiers: tuple[Modifier, ...] = ()
    components: tuple[Component, ...] = ()
    hsn_code: str = ""
    tax_inclusive: bool = False

    def modifier(self, modifier_id: str) -> Modifier:
        """Return one of this product's modifiers or raise ValueError."""
        for modifier in self.modifiers:
            if modifier.modifier_id == modifier_id:
                return modifier
        raise ValueError(f"{self.sku} has no modifier '{modifier_id}'.")


def _field(record: Any, name: str, kind: type, where: str) -> Any:
    value = record.get(name) if isinstance(record, dict) else None
    if type(value) is not kind or value == "":
        raise ValueError(f"Catalog {where}: '{name}' must be a valid {kind.__name__}.")
    return value


def _code(record: Any, name: str, where: str) -> str:
    value = _field(record, name, str, where)
    if not _CODE.fullmatch(value):
        raise ValueError(f"Catalog {where}: '{name}' may contain only letters, digits, '-' and '_'.")
    return value


def _parse_product(record: Any, where: str) -> dict[str, Any]:
    price = _field(record, "unit_price_paise", int, where)
    rate = _field(record, "gst_rate_bps", int, where)
    if price < 0 or not 0 <= rate <= MAX_GST_RATE_BPS:
        raise ValueError(f"Catalog {where}: price or GST rate is out of range.")
    active = record.get("active", True)
    if type(active) is not bool:
        raise ValueError(f"Catalog {where}: 'active' must be true or false.")
    hsn_code = record.get("hsn_code", "")
    if type(hsn_code) is not str:
        raise ValueError(f"Catalog {where}: 'hsn_code' must be a string.")
    tax_inclusive = record.get("tax_inclusive", False)
    if type(tax_inclusive) is not bool:
        raise ValueError(f"Catalog {where}: 'tax_inclusive' must be true or false.")
    modifiers = [
        (
            _code(m, "id", f"{where} modifier"),
            _field(m, "name", str, f"{where} modifier"),
            _field(m, "price_delta_paise", int, f"{where} modifier"),
        )
        for m in record.get("modifiers", [])
    ]
    if price + sum(min(delta, 0) for _, _, delta in modifiers) < 0:
        raise ValueError(f"Catalog {where}: modifiers can make the price negative.")
    components = [
        (_code(c, "sku", f"{where} component"), _field(c, "quantity", int, f"{where} component"))
        for c in record.get("components", [])
    ]
    if any(quantity < 1 for _, quantity in components):
        raise ValueError(f"Catalog {where}: component quantity must be at least 1.")
    return {
        "product": (
            _code(record, "sku", where),
            _field(record, "name", str, where),
            price,
            rate,
            int(active),
            hsn_code.strip(),
            int(tax_inclusive),
        ),
        "modifiers": modifiers,
        "components": components,
    }


class CatalogRepository:
    """SQLite-backed QSR product catalog."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def upsert_product(self, product: Product) -> None:
        """Create a product or change its price, name, GST rate, or active state."""
        with self._db.transaction(immediate=True) as conn:
            self._write_product(
                conn,
                (
                    product.sku,
                    product.name,
                    product.unit_price_paise,
                    product.gst_rate_bps,
                    int(product.active),
                    product.hsn_code,
                    int(product.tax_inclusive),
                ),
            )

    @staticmethod
    def _write_product(conn: sqlite3.Connection, values: tuple) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO products (sku, name, unit_price_paise, gst_rate_bps, active, hsn_code, tax_inclusive)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )

    def import_catalog(self, data: Any) -> int:
        """Create or replace the listed products with their modifiers and components.

        Products that are not listed stay unchanged. Everything is checked first and saved in
        one transaction, so an invalid entry changes nothing. Returns the number of products.
        """
        records = data.get("products") if isinstance(data, dict) else None
        if not isinstance(records, list) or not records:
            raise ValueError("Catalog must contain a non-empty 'products' list.")
        parsed = [_parse_product(record, f"product {number}") for number, record in enumerate(records, start=1)]

        try:
            with self._db.transaction(immediate=True) as conn:
                for entry in parsed:
                    sku = entry["product"][0]
                    self._write_product(conn, entry["product"])
                    conn.execute("DELETE FROM product_modifiers WHERE sku = ?", (sku,))
                    conn.execute("DELETE FROM combo_meals WHERE combo_sku = ?", (sku,))
                    conn.executemany(
                        "INSERT INTO product_modifiers (sku, modifier_id, name, price_delta_paise) VALUES (?, ?, ?, ?)",
                        [(sku, *modifier) for modifier in entry["modifiers"]],
                    )
                    conn.executemany(
                        "INSERT INTO combo_meals (combo_sku, component_sku, quantity) VALUES (?, ?, ?)",
                        [(sku, *component) for component in entry["components"]],
                    )
                invalid = conn.execute(
                    "SELECT combo_sku, component_sku FROM combo_meals WHERE component_sku NOT IN (SELECT sku FROM products) "
                    "OR component_sku IN (SELECT combo_sku FROM combo_meals)"
                ).fetchone()
                if invalid:
                    raise ValueError(
                        f"Catalog combo {invalid['combo_sku']}: component {invalid['component_sku']} "
                        "is unknown or is itself a combo."
                    )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Catalog lists the same modifier or component twice for one product.") from exc
        return len(parsed)

    def get_product(self, sku: str) -> Product:
        """Return an active product or raise ValueError."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT sku, name, unit_price_paise, gst_rate_bps, hsn_code, tax_inclusive "
                "FROM products WHERE sku = ? AND active = 1",
                (sku,),
            ).fetchone()
            if not row:
                raise ValueError(f"Unknown or inactive SKU: {sku}")
            return self._load(conn, row)

    def list_products(self) -> list[Product]:
        """Return active products ordered by SKU."""
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT sku, name, unit_price_paise, gst_rate_bps, hsn_code, tax_inclusive "
                "FROM products WHERE active = 1 ORDER BY sku"
            ).fetchall()
            return [self._load(conn, row) for row in rows]

    @staticmethod
    def _load(conn: sqlite3.Connection, row: sqlite3.Row) -> Product:
        modifiers = conn.execute(
            "SELECT modifier_id, name, price_delta_paise FROM product_modifiers WHERE sku = ? ORDER BY modifier_id",
            (row["sku"],),
        )
        components = conn.execute(
            "SELECT component_sku, name, quantity FROM combo_meals JOIN products ON sku = component_sku "
            "WHERE combo_sku = ? ORDER BY component_sku",
            (row["sku"],),
        )
        return Product(
            sku=row["sku"],
            name=row["name"],
            unit_price_paise=int(row["unit_price_paise"]),
            gst_rate_bps=int(row["gst_rate_bps"]),
            modifiers=tuple(Modifier(*m) for m in modifiers),
            components=tuple(Component(*c) for c in components),
            hsn_code=row["hsn_code"] or "",
            tax_inclusive=bool(row["tax_inclusive"]),
        )

    def seed_sample_qsr_catalog(self) -> None:
        """Seed synthetic QSR items with PLACEHOLDER GST rates (configurable per item)."""
        samples = [
            # Placeholder GST rates: 500 bps (5% = 2.5% CGST + 2.5% SGST), 1800 bps (18% = 9% + 9%)
            Product(sku="QSR-BGR-01", name="Classic Veg Burger", unit_price_paise=12000, gst_rate_bps=500),
            Product(sku="QSR-FRY-01", name="Salted Fries (M)", unit_price_paise=8000, gst_rate_bps=500),
            Product(sku="QSR-BEV-01", name="Sparkling Cola (M)", unit_price_paise=7000, gst_rate_bps=1800),
        ]
        for item in samples:
            self.upsert_product(item)

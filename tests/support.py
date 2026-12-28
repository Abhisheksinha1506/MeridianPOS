"""Shared fixtures for register tests."""

from __future__ import annotations

import logging
import shutil
import subprocess
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path

from meridian_pos.core import DatabaseManager, Role, load_store_config
from meridian_pos.peripherals import SimulatedPaymentTerminal
from meridian_pos.runtime import Cart, Tender, build_services

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "store_default.ini"
LEGACY_SQL = ROOT / "tests" / "fixtures" / "database_v1.sql"
SECRET = b"pricing-test-secret-0123456789abcdef"
DAY = "2026-12-27"
CATALOG = {
    "products": [
        {
            "sku": "BGR", "name": "Burger", "unit_price_paise": 12000, "gst_rate_bps": 500,
            "modifiers": [
                {"id": "CHEESE", "name": "Extra cheese", "price_delta_paise": 2000},
                {"id": "NOBUN", "name": "No bun", "price_delta_paise": -1000},
            ],
        },
        {"sku": "COLA", "name": "Cola", "unit_price_paise": 7000, "gst_rate_bps": 1800},
        {
            "sku": "MEAL", "name": "Burger meal", "unit_price_paise": 17000, "gst_rate_bps": 500,
            "components": [{"sku": "BGR", "quantity": 1}, {"sku": "COLA", "quantity": 1}],
        },
    ]
}


class SaleTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)
        self.config = load_store_config(CONFIG_PATH)
        self.terminal = SimulatedPaymentTerminal()
        self.pos = build_services(self.db, self.config, SECRET, payment_terminal=self.terminal)
        self.pos.catalog.import_catalog(CATALOG)
        for name, role in (("cash1", Role.CASHIER), ("boss1", Role.SUPERVISOR)):
            self.pos.auth.register_user(name, "synth-pass", role)
        self.cashier = self.pos.auth.authenticate("cash1", "synth-pass")
        self.boss = self.pos.auth.authenticate("boss1", "synth-pass")
        self.shift = self.pos.shifts.open_shift(self.cashier, DAY, 0)

    def cart(self, *lines: tuple) -> Cart:
        cart = Cart()
        for sku, quantity, *modifiers in lines:
            product = self.pos.catalog.get_product(sku)
            cart.add_item(product, quantity, [product.modifier(m) for m in modifiers])
        return cart

    def sell(self, cart: Cart, tenders: list[Tender], key: str = "k1", **kwargs):
        return self.pos.sales.complete_sale(self.cashier, self.shift, cart, tenders, key, **kwargs)

    def rows(self, sql: str) -> list[tuple]:
        with self.db.transaction() as conn:
            return [tuple(r) for r in conn.execute(sql)]


def create_certificate(directory: Path) -> tuple[Path, Path]:
    """Create a throw-away TLS certificate for 127.0.0.1 and localhost. Skips the test without openssl."""
    openssl = shutil.which("openssl")
    if openssl is None:
        raise unittest.SkipTest("openssl is not installed")
    certificate, private_key = directory / "server.crt", directory / "server.tlskey"
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-addext", "keyUsage=critical,digitalSignature,keyCertSign",
            "-keyout", str(private_key), "-out", str(certificate),
        ],
        check=True,
        capture_output=True,
    )
    private_key.chmod(0o600)
    return certificate, private_key


def close_log_files() -> None:
    """Close the log files that main() opened. Windows cannot delete a folder with an open file in it."""
    logger = logging.getLogger("meridian_pos")
    for handler in [h for h in logger.handlers if isinstance(h, RotatingFileHandler)]:
        logger.removeHandler(handler)
        handler.close()

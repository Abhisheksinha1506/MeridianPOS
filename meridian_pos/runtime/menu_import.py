"""Convert a menu CSV with rupee prices into the catalog JSON that catalog-import reads."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from ..core.database import DatabaseManager
from .cart import BPS_SCALE, Cart
from .catalog import CatalogRepository, Product, _parse_product

COLUMNS = (
    "type", "item_code", "name", "price_rupees", "price_includes_gst", "gst_percent", "option_code", "quantity", "active",
)
# Cells that each row type uses. Any other filled cell is an error, so that no input is dropped silently.
USED_CELLS = {
    "item": {"item_code", "name", "price_rupees", "price_includes_gst", "gst_percent", "active"},
    "modifier": {"item_code", "option_code", "name", "price_rupees"},
    "combo_item": {"item_code", "option_code", "quantity"},
}
CHECKED_QUANTITIES = (1, 2, 3, 10)
MAX_GST_PERCENT = 100
SEARCH_PAISE = 3
_NUMBER = re.compile(r"[+-]?[0-9]{1,7}(\.[0-9]{1,2})?")
_YES_NO = {"yes": True, "no": False}


@dataclass(frozen=True)
class MenuItem:
    """One item as written in the menu, next to what the till stores and charges for it."""

    sku: str
    name: str
    menu_paise: int
    includes_gst: bool
    stored_paise: int
    gst_rate_bps: int
    customer_paise: int


@dataclass(frozen=True)
class Menu:
    """Checked menu. differences lists where prices that include GST are not charged exactly."""

    catalog: dict[str, Any]
    items: list[MenuItem]
    differences: list[str]


def rupees(paise: int) -> str:
    return f"{Decimal(paise) / 100:.2f}"


def read_menu(path: Path) -> Menu:
    """Read and check a menu CSV. Raises one ValueError that lists every mistake with its row number."""
    problems: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    for number, row in _read_rows(path):
        _read_row(number, row, entries, problems)
    for entry in entries.values():
        for number, code in entry["component_rows"]:
            if code not in entries:
                problems.append(f"row {number}: there is no item {code or '(empty)'}")
    if not entries and not problems:
        problems.append("the file has no items")
    if problems:
        raise ValueError("The menu has mistakes:\n  " + "\n  ".join(problems))

    items, differences = [], []
    for sku, entry in entries.items():
        items.append(_price_item(sku, entry, differences))
        try:
            _parse_product(entry["record"], f"row {entry['row']}")
        except ValueError as exc:
            problems.append(str(exc))
    if problems:
        raise ValueError("The menu has mistakes:\n  " + "\n  ".join(problems))

    catalog = {"products": [entry["record"] for entry in entries.values()]}
    db = DatabaseManager(":memory:")
    try:
        CatalogRepository(db).import_catalog(catalog)
    finally:
        db.close()
    return Menu(catalog, items, differences)


def _read_rows(path: Path) -> list[tuple[int, dict[str, str]]]:
    """Return the non-empty rows with their line numbers. Accepts the byte-order mark that Excel writes."""
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.reader(file)
            header = [cell.strip() for cell in next(reader, [])]
            if sorted(header) != sorted(COLUMNS):
                wrong = sorted(set(header) ^ set(COLUMNS)) or sorted({name for name in header if header.count(name) > 1})
                raise ValueError(
                    f"The first row must hold exactly these columns: {', '.join(COLUMNS)}. "
                    f"Missing, unknown, or repeated: {', '.join(name or '(empty)' for name in wrong)}."
                )
            rows = []
            for cells in reader:
                cells = [cell.strip() for cell in cells]
                if any(cells):
                    row = dict.fromkeys(COLUMNS, "") | dict(zip(header, cells))
                    row["extra"] = "".join(cells[len(header):])
                    rows.append((reader.line_num, row))
            return rows
    except UnicodeDecodeError as exc:
        raise ValueError("The file is not UTF-8. In Excel, save it as 'CSV UTF-8'.") from exc
    except csv.Error as exc:
        raise ValueError(f"The file is not a valid CSV: {exc}") from exc


def _read_row(number: int, row: dict[str, str], entries: dict[str, dict[str, Any]], problems: list[str]) -> None:
    """Add one row to entries, or its mistakes to problems."""

    def problem(text: str) -> None:
        problems.append(f"row {number}: {text}")

    def number_in(name: str, rule: str) -> int:
        """Return the cell in hundredths (paise, or basis points for a percentage)."""
        if not _NUMBER.fullmatch(row[name]):
            problem(f"{name} must be {rule}, with at most two decimals and no other signs")
            return 0
        return int(Decimal(row[name]) * 100)

    def yes_no(name: str, default: str = "") -> bool:
        answer = _YES_NO.get(row[name].lower() or default)
        if answer is None:
            problem(f"{name} must be yes or no")
        return bool(answer)

    kind = row["type"].lower()
    if kind not in USED_CELLS:
        problem(f"type must be one of: {', '.join(USED_CELLS)}")
        return
    if row["extra"]:
        problem("too many cells")
    for name in COLUMNS[1:]:
        if row[name] and name not in USED_CELLS[kind]:
            problem(f"{name} must be empty for type {kind}")
    if "name" in USED_CELLS[kind] and not row["name"]:
        problem("name is empty")

    sku = row["item_code"]
    if kind == "item":
        price = number_in("price_rupees", "a price such as 120.00")
        if price < 0:
            problem("price_rupees must not be negative")
        rate = number_in("gst_percent", "a percentage such as 7 for 7%")
        if 0 < rate < 100:
            problem("gst_percent is below 1; write 7 for 7%, not 0.07")
        elif not 0 <= rate <= MAX_GST_PERCENT * 100:
            problem(f"gst_percent must be 0 to {MAX_GST_PERCENT}")
        includes, active = yes_no("price_includes_gst"), yes_no("active", default="yes")
        if sku in entries:
            problem(f"item {sku} is already in row {entries[sku]['row']}")
            return
        entries[sku] = {
            "row": number, "menu_paise": price, "includes_gst": includes, "options": {}, "component_rows": [],
            "record": {
                "sku": sku, "name": row["name"], "unit_price_paise": price, "gst_rate_bps": rate, "active": active,
                "modifiers": [], "components": [],
            },
        }
        return

    price = number_in("price_rupees", "a price change such as 20.00 or -10.00") if kind == "modifier" else 0
    quantity = row["quantity"]
    if kind == "combo_item" and not re.fullmatch(r"[1-9][0-9]{0,2}", quantity):
        problem("quantity must be a whole number from 1 to 999")
        quantity = "1"
    entry = entries.get(sku)
    if entry is None:
        problem(f"there is no item {sku or '(empty)'} above this row")
        return
    code = row["option_code"]
    if code in entry["options"]:
        problem(f"{code} is already in row {entry['options'][code]}")
        return
    entry["options"][code] = number
    if kind == "modifier":
        entry["record"]["modifiers"].append({"id": code, "name": row["name"], "price_delta_paise": price})
    else:
        entry["component_rows"].append((number, code))
        entry["record"]["components"].append({"sku": code, "quantity": int(quantity)})


def _price_item(sku: str, entry: dict[str, Any], differences: list[str]) -> MenuItem:
    """Replace prices that include GST by the closest prices before GST, and note what stays different."""
    record, rate = entry["record"], entry["record"]["gst_rate_bps"]
    menu_paise = entry["menu_paise"]
    if entry["includes_gst"]:
        base = _closest_net(menu_paise, menu_paise, rate, 0)
        record["unit_price_paise"] = base
        _note_differences(sku, base, menu_paise, rate, differences)
        for modifier in record["modifiers"]:
            change = modifier["price_delta_paise"]
            net = _closest_net(change, menu_paise + change, rate, base)
            modifier["price_delta_paise"] = net
            _note_differences(f"{sku} with {modifier['id']}", base + net, menu_paise + change, rate, differences)
    stored = record["unit_price_paise"]
    return MenuItem(sku, record["name"], menu_paise, entry["includes_gst"], stored, rate, _charged(stored, rate, 1))


def _charged(net_paise: int, rate_bps: int, quantity: int) -> int:
    """Return what the till charges, from the same cart that prices real orders."""
    cart = Cart()
    cart.add_item(Product("ITEM", "Item", net_paise, rate_bps), quantity)
    return cart.total_paise


def _closest_net(gross_part: int, gross_total: int, rate_bps: int, base: int) -> int:
    """Return the net for gross_part so that base plus this net is charged closest to gross_total."""
    exact = Decimal(gross_part) * BPS_SCALE / (BPS_SCALE + rate_bps)
    middle = int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return min(
        range(middle - SEARCH_PAISE, middle + SEARCH_PAISE + 1),
        key=lambda net: (abs(_charged(base + net, rate_bps, 1) - gross_total), abs(net - middle)),
    )


def _note_differences(label: str, net_paise: int, menu_paise: int, rate_bps: int, differences: list[str]) -> None:
    notes = []
    for quantity in CHECKED_QUANTITIES:
        difference = _charged(net_paise, rate_bps, quantity) - menu_paise * quantity
        if difference:
            notes.append(f"{quantity} x is {rupees(abs(difference))} {'more' if difference > 0 else 'less'}")
    if notes:
        differences.append(f"{label}: {', '.join(notes)}")

"""Cart pricing: modifiers, discounts, and tax-exclusive or tax-inclusive GST in integer paise."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

from ..core.localization import StoreLocalization
from .catalog import Component, Modifier, Product

BPS_SCALE = 10_000


def apply_bps(amount_paise: int, bps: int) -> int:
    """Return amount x bps / 10000, rounded half up to a whole paisa."""
    exact = Decimal(amount_paise) * Decimal(bps) / Decimal(BPS_SCALE)
    return int(exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def round_to_unit(paise: int) -> int:
    """Round an amount half up to a whole currency unit, such as a rupee."""
    return int((Decimal(paise) / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) * 100


def allocate(amount: int, weights: list[int]) -> list[int]:
    """Split amount in proportion to weights so that the parts add up to amount exactly."""
    total = sum(weights)
    if total == 0:
        return [0] * len(weights)
    parts = [amount * weight // total for weight in weights]
    by_remainder = sorted(range(len(weights)), key=lambda i: (-(amount * weights[i] % total), i))
    for index in by_remainder[: amount - sum(parts)]:
        parts[index] += 1
    return parts


@dataclass(frozen=True)
class Discount:
    """Fixed or percentage discount. Create it with fixed() or percent()."""

    paise: int = 0
    bps: int = 0

    @classmethod
    def fixed(cls, paise: int) -> "Discount":
        if paise < 1:
            raise ValueError("A discount must be at least 1 paisa.")
        return cls(paise=paise)

    @classmethod
    def percent(cls, bps: int) -> "Discount":
        if not 1 <= bps <= BPS_SCALE:
            raise ValueError("A percentage discount must be above 0% and at most 100%.")
        return cls(bps=bps)

    def amount_on(self, base_paise: int) -> int:
        """Return the discount for a base amount, never more than the base itself."""
        return min(base_paise, self.paise or apply_bps(base_paise, self.bps))


@dataclass(frozen=True)
class CartLine:
    """Line item. subtotal_paise is the taxable value after discounts and before GST."""

    sku: str
    name: str
    quantity: int
    unit_price_paise: int
    gst_rate_bps: int
    line_id: str = ""
    discount_paise: int = 0
    modifiers: tuple[Modifier, ...] = ()
    components: tuple[Component, ...] = ()
    tax_system: str = "split_gst"
    hsn_code: str = ""
    tax_inclusive: bool = False

    @property
    def gross_paise(self) -> int:
        return self.unit_price_paise * self.quantity

    @property
    def net_paise(self) -> int:
        """Price after discounts, as listed: with GST for a tax-inclusive product, else without."""
        return self.gross_paise - self.discount_paise

    @property
    def subtotal_paise(self) -> int:
        if not self.tax_inclusive:
            return self.net_paise
        exact = Decimal(self.net_paise) * Decimal(BPS_SCALE) / Decimal(BPS_SCALE + self.gst_rate_bps)
        return int(exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    def _inclusive_tax(self) -> int:
        return self.net_paise - self.subtotal_paise

    @property
    def cgst_paise(self) -> int:
        if self.tax_system == "igst":
            return 0
        if self.tax_inclusive:
            total_tax = self._inclusive_tax()
            return total_tax if self.tax_system == "single" else total_tax // 2
        if self.tax_system == "single":
            return apply_bps(self.subtotal_paise, self.gst_rate_bps)
        return apply_bps(self.subtotal_paise, self.gst_rate_bps // 2)

    @property
    def sgst_paise(self) -> int:
        if self.tax_system in {"single", "igst"}:
            return 0
        if self.tax_inclusive:
            total_tax = self._inclusive_tax()
            return total_tax - total_tax // 2
        return apply_bps(self.subtotal_paise, self.gst_rate_bps - self.gst_rate_bps // 2)

    @property
    def igst_paise(self) -> int:
        if self.tax_system != "igst":
            return 0
        if self.tax_inclusive:
            return self._inclusive_tax()
        return apply_bps(self.subtotal_paise, self.gst_rate_bps)

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise

    @property
    def total_paise(self) -> int:
        if self.tax_inclusive:
            return self.net_paise
        return self.subtotal_paise + self.tax_paise

    def as_record(self) -> dict[str, Any]:
        """Return the stored form used in sales, IDC batches, reports, and returns."""
        return {
            "line_id": self.line_id,
            "sku": self.sku,
            "name": self.name,
            "qty": self.quantity,
            "unit_price_paise": self.unit_price_paise,
            "gst_rate_bps": self.gst_rate_bps,
            "hsn_code": self.hsn_code,
            "tax_inclusive": self.tax_inclusive,
            "discount_paise": self.discount_paise,
            "subtotal_paise": self.subtotal_paise,
            "cgst_paise": self.cgst_paise,
            "sgst_paise": self.sgst_paise,
            "igst_paise": self.igst_paise,
            "modifiers": [{"id": m.modifier_id, "name": m.name} for m in self.modifiers],
            "components": [{"sku": c.sku, "quantity": c.quantity} for c in self.components],
        }


@dataclass
class Cart:
    """Stateful cashier cart. A product with different modifiers makes separate lines."""

    items: dict[str, CartLine] = field(default_factory=dict)
    _line_discounts: dict[str, Discount] = field(default_factory=dict)
    _order_discount: Discount | None = None
    tax_system: str = "split_gst"
    round_off: bool = False

    @classmethod
    def for_store(cls, localization: StoreLocalization) -> "Cart":
        """Create an empty cart with the store's tax and rounding rules."""
        return cls(tax_system=localization.tax_system, round_off=localization.round_off)

    def add_item(self, product: Product, quantity: int = 1, modifiers: Iterable[Modifier] = ()) -> str:
        """Add a product and return its line ID (the SKU, plus any modifier IDs)."""
        if quantity <= 0:
            raise ValueError("Quantity must be positive.")
        chosen = tuple(sorted(modifiers, key=lambda m: m.modifier_id))
        if len(set(chosen)) != len(chosen):
            raise ValueError("A modifier can be used only once per item.")
        line_id = "+".join([product.sku, *(m.modifier_id for m in chosen)])
        existing = self.items.get(line_id)
        self.items[line_id] = CartLine(
            line_id=line_id,
            sku=product.sku,
            name=product.name,
            quantity=(existing.quantity if existing else 0) + quantity,
            unit_price_paise=product.unit_price_paise + sum(m.price_delta_paise for m in chosen),
            gst_rate_bps=product.gst_rate_bps,
            modifiers=chosen,
            components=product.components,
            tax_system=self.tax_system,
            hsn_code=product.hsn_code,
            tax_inclusive=product.tax_inclusive,
        )
        return line_id

    def remove_item(self, line_id: str) -> None:
        """Remove a line and its discount. An unknown line is ignored."""
        self.items.pop(line_id, None)
        self._line_discounts.pop(line_id, None)

    def discount_line(self, line_id: str, discount: Discount) -> None:
        """Set the discount for a whole line, replacing an earlier one."""
        if line_id not in self.items:
            raise ValueError(f"{line_id} is not in the cart.")
        self._line_discounts[line_id] = discount

    def discount_order(self, discount: Discount) -> None:
        """Set the order discount, replacing an earlier one. It applies after line discounts."""
        self._order_discount = discount

    def priced_lines(self) -> list[CartLine]:
        """Return the lines with line discounts and their share of the order discount."""
        lines = [
            replace(line, discount_paise=self._line_discounts[line_id].amount_on(line.gross_paise))
            if line_id in self._line_discounts
            else line
            for line_id, line in self.items.items()
        ]
        if self._order_discount is None:
            return lines
        bases = [line.net_paise for line in lines]
        shares = allocate(self._order_discount.amount_on(sum(bases)), bases)
        return [replace(line, discount_paise=line.discount_paise + share) for line, share in zip(lines, shares)]

    @property
    def discount_paise(self) -> int:
        return sum(line.discount_paise for line in self.priced_lines())

    @property
    def subtotal_paise(self) -> int:
        return sum(line.subtotal_paise for line in self.priced_lines())

    @property
    def cgst_paise(self) -> int:
        return sum(line.cgst_paise for line in self.priced_lines())

    @property
    def sgst_paise(self) -> int:
        return sum(line.sgst_paise for line in self.priced_lines())

    @property
    def igst_paise(self) -> int:
        return sum(line.igst_paise for line in self.priced_lines())

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise

    @property
    def round_off_paise(self) -> int:
        if not self.round_off:
            return 0
        raw = sum(line.total_paise for line in self.priced_lines())
        return round_to_unit(raw) - raw

    @property
    def total_paise(self) -> int:
        return sum(line.total_paise for line in self.priced_lines()) + self.round_off_paise

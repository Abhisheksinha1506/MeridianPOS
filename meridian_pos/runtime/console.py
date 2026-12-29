"""Interactive cashier console."""

from __future__ import annotations

import cmd
import shlex
import sqlite3
import sys
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import IO, Callable
from zoneinfo import ZoneInfo

from ..core.localization import format_money
from ..core.security import APPROVERS, SecurityError, SessionToken
from ..peripherals.hal import PeripheralError
from ..peripherals.qr import qr_as_text
from .cart import Cart, Discount
from .payments import CASH, TENDER_NAMES, Tender, clean_reference
from .cash import MOVEMENT_SIGNS
from .register import SaleReceipt, Shift
from .reports import x_report
from .returns import CreditNote, RefundDue
from .services import RegisterServices, upi_payment_rows

EXPECTED_ERRORS = (ValueError, RuntimeError, SecurityError, PeripheralError, OSError, sqlite3.Error)


def _whole_number(text: str, name: str) -> int:
    if not text.isascii() or not text.isdigit():
        raise ValueError(f"{name} must be a whole number of zero or more.")
    return int(text)


def _parse_discount(text: str) -> Discount:
    """Read '10%' or '7.5%' as a percentage and a plain whole number as paise."""
    if not text.endswith("%"):
        return Discount.fixed(_whole_number(text, "Discount"))
    try:
        bps = Decimal(text[:-1]) * 100
    except InvalidOperation:
        raise ValueError("Discount must be paise, or a percentage such as 7.5%.") from None
    if not bps.is_finite() or bps != bps.to_integral_value():
        raise ValueError("A percentage can have at most two decimal places.")
    return Discount.percent(int(bps))


class RegisterConsole(cmd.Cmd):
    """Line-based till session. Amounts are entered in whole paise."""

    intro = "MeridianPOS register. Type 'help' for commands. Amounts are in minor units (e.g. 100 = 1.00)."
    identchars = cmd.Cmd.identchars + "-"

    def __init__(
        self,
        services: RegisterServices,
        read_password: Callable[[str], str],
        stdin: IO[str] | None = None,
        stdout: IO[str] | None = None,
    ) -> None:
        super().__init__(stdin=stdin, stdout=stdout)
        self._services = services
        self.read_password = read_password
        self._token: SessionToken | None = None
        self._new_sale()

    # --- command handling -------------------------------------------------

    @property
    def prompt(self) -> str:  # type: ignore[override]
        return f"{self._token.username if self._token else 'logged out'}> "

    def onecmd(self, line: str) -> bool:
        """Run one command and print an expected failure as a single line."""
        name, _, rest = line.strip().partition(" ")
        try:
            return bool(super().onecmd(f"{name.replace('-', '_')} {rest}".strip()))
        except EXPECTED_ERRORS as exc:
            self._print("Error: " + " ".join(str(exc).split()))
            return False

    def emptyline(self) -> bool:
        return False

    def default(self, line: str) -> None:
        raise ValueError(f"Unknown command '{line.split()[0].replace('_', '-')}'. Type 'help'.")

    def do_help(self, arg: str) -> None:
        """help - show all commands"""
        for name in self.get_names():
            doc = getattr(self, name).__doc__ if name.startswith("do_") else None
            if doc:
                self._print("  " + doc.strip().splitlines()[0])

    def _print(self, text: str) -> None:
        self.stdout.write(text + "\n")

    def _ask(self, prompt: str) -> str:
        """Ask for one value in the middle of a command."""
        if self.use_rawinput and self.stdin is sys.stdin:
            try:
                return input(prompt).strip()
            except EOFError:  # Ctrl+D answers with nothing.
                return ""
        self.stdout.write(prompt)
        return self.stdin.readline().strip()

    def _money(self, minor_units: int) -> str:
        return format_money(minor_units, self._services.localization.current().profile.currency_code)

    def _tax_name(self) -> str:
        return self._services.localization.current().profile.tax_name

    @staticmethod
    def _args(arg: str, minimum: int, maximum: int, usage: str) -> list[str]:
        parts = shlex.split(arg)
        if not minimum <= len(parts) <= maximum:
            raise ValueError(f"Usage: {usage}")
        return parts

    def _require_login(self) -> SessionToken:
        if self._token is None:
            raise ValueError("Log in first.")
        self._services.auth.verify_token(self._token)
        return self._token

    def _require_shift(self) -> Shift:
        shift = self._services.shifts.get_open_shift()
        if shift is None:
            raise ValueError("Open a shift first.")
        return shift

    def _new_sale(self) -> None:
        self._cart = Cart.for_store(self._services.localization.current())
        self._approval: SessionToken | None = None
        self._sale_key = str(uuid.uuid4())

    # --- session ----------------------------------------------------------

    def do_login(self, arg: str) -> None:
        """login <username> - log in; the password is asked for separately"""
        [username] = self._args(arg, 1, 1, "login <username>")
        self._token = self._services.auth.authenticate(username, self.read_password("Password: "))
        self._print(f"Logged in as {username} ({self._token.role.value}).")

    def do_logout(self, arg: str) -> None:
        """logout - log out; the shift stays open and the cart is kept"""
        self._token = None
        self._print("Logged out.")

    def do_quit(self, arg: str) -> bool:
        """quit - leave the register; the shift stays open"""
        if self._cart.items:
            raise ValueError("The cart is not paid. Use 'clear' first to drop it.")
        return True

    def do_EOF(self, arg: str) -> bool:
        self._print("")
        return True

    # --- shift ------------------------------------------------------------

    def do_open_shift(self, arg: str) -> None:
        """open-shift [float-paise] [YYYY-MM-DD] - open a shift; the date defaults to today in the store"""
        token = self._require_login()
        parts = self._args(arg, 0, 2, "open-shift [float-paise] [YYYY-MM-DD]")
        config = self._services.config
        opening = _whole_number(parts[0], "Float") if parts else config.default_opening_float_paise
        day = parts[1] if len(parts) > 1 else datetime.now(ZoneInfo(config.timezone)).date().isoformat()
        shift = self._services.shifts.open_shift(token, day, opening)
        self._print(f"Shift open for {shift.business_date} with float {self._money(opening)}.")

    def do_close_shift(self, arg: str) -> None:
        """close-shift <counted-paise> - count the drawer first, then close the shift and show the difference"""
        token = self._require_login()
        [count] = self._args(arg, 1, 1, "close-shift <counted-paise>")
        counted = _whole_number(count, "Counted cash")
        if self._cart.items:
            raise ValueError("The cart is not paid. Use 'clear' first to drop it.")
        report = self._services.shifts.close_shift(token, counted)
        self._print(f"Shift closed: {report.committed_sale_count} sale(s), {self._money(report.shift_total_paise)}.")
        self._print(f"Returns: {report.shift_return_count}, {self._money(report.shift_return_paise)}")
        self._print(f"Expected cash: {self._money(report.expected_cash_paise)}")
        self._print(f"Counted cash: {self._money(counted)}, difference {self._money(report.variance_paise)}")
        self._print(f"Day total: {self._money(report.day_total_paise)} in {report.day_sale_count} sale(s)")

    def do_cash(self, arg: str) -> None:
        """cash <type> <paise> <reason> - types: float_in, paid_in, safe_drop, pickup, paid_out; the last three need a supervisor"""
        token = self._require_login()
        kind, amount, *reason = self._args(arg, 3, 50, f"cash <{'|'.join(MOVEMENT_SIGNS)}> <paise> <reason>")
        paise = _whole_number(amount, "Amount")
        shift = self._require_shift()
        approval = None
        if MOVEMENT_SIGNS.get(kind, 1) < 0 and token.role not in APPROVERS:
            approval = self._supervisor_login(self._ask("Supervisor: "))
        self._services.cash.record(token, shift, kind, paise, " ".join(reason), str(uuid.uuid4()), approval)
        self._print(f"Recorded {kind} of {self._money(paise)}.")

    def do_x_report(self, arg: str) -> None:
        """x-report - show shift totals without closing; supervisors only"""
        self._services.auth.verify_token(self._require_login(), required_roles=APPROVERS)
        report = x_report(self._services.db, self._require_shift().shift_id)
        self._print(f"Sales {report['sales']['count']}: {self._money(report['sales']['total_paise'])}")
        self._print(f"Returns and voids: {self._money(report['returns']['total_paise'])}")
        self._print(f"Net: {self._money(report['net']['total_paise'])}, {self._tax_name()} {self._money(report['net']['tax_paise'])}")
        for kind, amounts in report["tenders"].items():
            self._print(f"  {TENDER_NAMES[kind]}: {self._money(amounts['net_paise'])}")
        self._print(f"Expected cash: {self._money(report['expected_cash_paise'])}")

    # --- cart -------------------------------------------------------------

    def do_items(self, arg: str) -> None:
        """items - list products on sale"""
        products = self._services.catalog.list_products()
        if not products:
            raise ValueError("The catalog is empty.")
        for product in products:
            self._print(f"{product.sku:<14} {product.name:<28} {self._money(product.unit_price_paise):>14}")
            for modifier in product.modifiers:
                self._print(f"    {modifier.modifier_id:<14} {modifier.name:<24} {self._money(modifier.price_delta_paise):>14}")

    def do_add(self, arg: str) -> None:
        """add <sku> [quantity] [modifier ...] - add a product to the cart"""
        self._require_login()
        parts = self._args(arg, 1, 20, "add <sku> [quantity] [modifier ...]")
        quantity = _whole_number(parts[1], "Quantity") if len(parts) > 1 else 1
        product = self._services.catalog.get_product(parts[0])
        if not self._cart.items:  # The store's tax rules may have changed since the last sale.
            store = self._services.localization.current()
            self._cart.tax_system, self._cart.round_off = store.tax_system, store.round_off
        line_id = self._cart.add_item(product, quantity, [product.modifier(code) for code in parts[2:]])
        self._print(f"Added {quantity} x {product.name} as {line_id}. Total {self._money(self._cart.total_paise)}.")

    def do_remove(self, arg: str) -> None:
        """remove <line> - remove a line; 'cart' shows the line names"""
        self._require_login()
        [line_id] = self._args(arg, 1, 1, "remove <line>")
        if line_id not in self._cart.items:
            raise ValueError(f"{line_id} is not in the cart.")
        self._cart.remove_item(line_id)
        self._print(f"Removed {line_id}. Total {self._money(self._cart.total_paise)}.")

    def do_cart(self, arg: str) -> None:
        """cart - show the cart"""
        if not self._cart.items:
            self._print("The cart is empty.")
            return
        for line in self._cart.priced_lines():
            self._print(f"{line.quantity:>3} x {line.name:<28} {self._money(line.gross_paise):>14}  {line.line_id}")
            if line.discount_paise:
                self._print(f"      {'Discount':<28} {self._money(-line.discount_paise):>14}")
        self._print(f"{self._tax_name()} {self._money(self._cart.tax_paise)}")
        if self._cart.round_off_paise:
            self._print(f"Round off {self._money(self._cart.round_off_paise)}")
        self._print(f"TOTAL {self._money(self._cart.total_paise)}")

    def do_clear(self, arg: str) -> None:
        """clear - empty the cart"""
        self._new_sale()
        self._print("The cart is empty.")

    def do_discount(self, arg: str) -> None:
        """discount <line|order> <paise|N%> [supervisor] - cashiers must name a supervisor, who enters a password"""
        token = self._require_login()
        usage = "discount <line|order> <paise|N%> [supervisor]"
        target, amount, *approver = self._args(arg, 2, 3, usage)
        discount = _parse_discount(amount)
        if target != "order" and target not in self._cart.items:
            raise ValueError(f"{target} is not in the cart.")
        if token.role not in APPROVERS:  # Each discount needs its own approval, also a changed one.
            if not approver:
                raise ValueError(f"A discount needs a supervisor. Usage: {usage}")
            self._approval = self._supervisor_login(approver[0])
        if target == "order":
            self._cart.discount_order(discount)
        else:
            self._cart.discount_line(target, discount)
        self._print(f"Discount set. Total {self._money(self._cart.total_paise)}.")

    def _supervisor_login(self, username: str) -> SessionToken:
        auth = self._services.auth
        approval = auth.authenticate(username, self.read_password(f"Password for {username}: "))
        auth.verify_token(approval, required_roles=APPROVERS)
        return approval

    # --- payment ----------------------------------------------------------

    def do_pay_cash(self, arg: str) -> None:
        """pay-cash <paise> - take cash and finish the sale"""
        [amount] = self._args(arg, 1, 1, "pay-cash <paise>")
        self._pay([Tender(CASH, _whole_number(amount, "Cash"))])

    def do_pay(self, arg: str) -> None:
        """pay <type> <paise> [<type> <paise> ...] - split payment; types: cash, card, upi, meal_voucher"""
        parts = self._args(arg, 2, 2 * len(TENDER_NAMES), "pay <type> <paise> [<type> <paise> ...]")
        if len(parts) % 2:
            raise ValueError("Give an amount for every payment type.")
        self._pay([Tender(kind, _whole_number(paise, "Amount")) for kind, paise in zip(parts[::2], parts[1::2])])

    def _pay(self, tenders: list[Tender]) -> None:
        token = self._require_login()
        shift = self._require_shift()
        tenders = [self._confirmed(tender) for tender in tenders]
        receipt = self._services.sales.complete_sale(
            token, shift, self._cart, tenders, self._sale_key, approval=self._approval
        )
        self._finish_sale(receipt)

    def _confirmed(self, tender: Tender) -> Tender:
        """Let staff take an electronic payment outside MeridianPOS and enter its reference, if that is the setup."""
        if tender.tender_type == CASH or self._services.payment_terminal.confirms_payments:
            return tender
        name, amount = TENDER_NAMES[tender.tender_type], self._money(tender.amount_paise)
        if tender.tender_type == "upi":
            store = self._services.localization.current()
            self._print(qr_as_text(upi_payment_rows(store, tender.amount_paise, self._sale_key.replace("-", ""))))
            self._print(f"{amount} to {store.upi_id}. Check that the money arrived.")
        return replace(tender, reference=clean_reference(self._ask(f"{name} {amount}, reference: ")))

    def _finish_sale(self, receipt: SaleReceipt) -> None:
        self._new_sale()
        self._print(receipt.receipt_text)
        self._print(f"Change due: {self._money(receipt.change_paise)}")
        if receipt.device_warning:
            self._print(f"Warning: sale {receipt.invoice_no} is saved, but {receipt.device_warning}. Use 'reprint'.")
        if receipt.low_stock:
            self._print(f"Warning: low stock: {', '.join(receipt.low_stock)}")

    def do_reprint(self, arg: str) -> None:
        """reprint [invoice-no] - print a receipt again; the default is the last sale"""
        token = self._require_login()
        parts = self._args(arg, 0, 1, "reprint [invoice-no]")
        self._print(self._services.sales.reprint(token, parts[0] if parts else None))

    # --- voids and returns --------------------------------------------------

    def do_void(self, arg: str) -> None:
        """void <invoice-no> "<reason>" [supervisor] - reverse a whole sale of today"""
        token = self._require_login()
        invoice_no, reason, *approver = self._args(arg, 2, 3, 'void <invoice-no> "<reason>" [supervisor]')
        self._show_credit_note(
            self._services.returns.void_sale(
                token, self._require_shift(), invoice_no, reason, str(uuid.uuid4()), self._approval_for(token, approver)
            )
        )

    def do_return(self, arg: str) -> None:
        """return <invoice-no> "<reason>" <line>=<quantity> [...] [supervisor] - return items of any sale"""
        token = self._require_login()
        usage = 'return <invoice-no> "<reason>" <line>=<quantity> [...] [supervisor]'
        invoice_no, reason, *rest = self._args(arg, 3, 50, usage)
        quantities = {}
        for part in rest:
            line_id, separator, quantity = part.rpartition("=")
            if separator:
                quantities[line_id] = _whole_number(quantity, "Quantity")
        approver = [part for part in rest if "=" not in part]
        if len(approver) > 1:
            raise ValueError(f"Usage: {usage}")
        self._show_credit_note(
            self._services.returns.return_items(
                token,
                self._require_shift(),
                invoice_no,
                quantities,
                reason,
                str(uuid.uuid4()),
                self._approval_for(token, approver),
            )
        )

    def do_finish_returns(self, arg: str) -> None:
        """finish-returns - finish returns whose card or UPI refund was not confirmed"""
        token = self._require_login()
        for item in self._services.returns.pending_returns():
            self._print(f"Return for invoice {item['invoice_no']}, {self._money(item['total_paise'])}")
            self._show_credit_note(self._confirm_refunds(token, item["return_id"], item["refunds_due"]))
        finished, pending = self._services.returns.finish_pending_returns()
        self._print(f"Finished {finished} return(s), {pending} still pending.")

    def do_cancel_return(self, arg: str) -> None:
        """cancel-return <invoice-no> [supervisor] - drop a return that still waits for its refund"""
        token = self._require_login()
        invoice_no, *approver = self._args(arg, 1, 2, "cancel-return <invoice-no> [supervisor]")
        waiting = [item for item in self._services.returns.pending_returns() if item["invoice_no"] == invoice_no]
        if not waiting:
            raise ValueError(f"No return of {invoice_no} waits for a refund.")
        self._services.returns.cancel_return(token, waiting[-1]["return_id"], self._approval_for(token, approver))
        self._print(f"Return of {invoice_no} cancelled.")

    def _confirm_refunds(self, token: SessionToken, return_id: str, refunds_due: tuple[RefundDue, ...]) -> CreditNote:
        """Ask for the reference of each refund that staff make outside MeridianPOS."""
        references = {}
        for due in refunds_due:
            name, amount = TENDER_NAMES[due.tender_type], self._money(due.amount_paise)
            answer = self._ask(f"Refund {amount} by {name} (paid with {due.paid_reference}), then enter its reference: ")
            if not answer:
                raise ValueError("The return waits for its refund. Use finish-returns, or cancel-return.")
            references[due.refund_id] = answer
        return self._services.returns.confirm_refunds(token, return_id, references)

    def _approval_for(self, token: SessionToken, approver: list[str]) -> SessionToken | None:
        return self._supervisor_login(approver[0]) if approver and token.role not in APPROVERS else None

    def _show_credit_note(self, note: CreditNote) -> None:
        if note.refunds_due:
            note = self._confirm_refunds(self._require_login(), note.return_id, note.refunds_due)
        self._print(note.receipt_text)
        self._print(f"Cash to hand back: {self._money(note.cash_refund_paise)}")
        if note.device_warning:
            self._print(f"Warning: credit note {note.credit_note_no} is saved, but {note.device_warning}.")

    # --- stock --------------------------------------------------------------

    def do_stock(self, arg: str) -> None:
        """stock - show tracked stock"""
        self._require_login()
        items = self._services.inventory.list_stock()
        if not items:
            self._print("No product is tracked.")
        for item in items:
            low = "  LOW" if item.on_hand <= item.low_threshold else ""
            self._print(f"{item.sku:<14} {item.name:<28} {item.on_hand:>6}{low}")

    def do_stock_adjust(self, arg: str) -> None:
        """stock-adjust <sku> <+N|-N> <reason> - change stock; supervisors only"""
        token = self._require_login()
        sku, change, *reason = self._args(arg, 3, 50, "stock-adjust <sku> <+N|-N> <reason>")
        sign = -1 if change.startswith("-") else 1
        quantity = sign * _whole_number(change.lstrip("+-"), "Quantity")
        self._print(f"{sku}: {self._services.inventory.adjust(token, sku, quantity, ' '.join(reason))} on hand.")

    def do_stock_threshold(self, arg: str) -> None:
        """stock-threshold <sku> <quantity> - warn at this quantity; supervisors only"""
        token = self._require_login()
        sku, quantity = self._args(arg, 2, 2, "stock-threshold <sku> <quantity>")
        self._services.inventory.set_threshold(token, sku, _whole_number(quantity, "Quantity"))
        self._print(f"{sku}: low-stock warning at {quantity}.")

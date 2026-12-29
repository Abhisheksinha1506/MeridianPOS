"""JSON API behind the web console. It uses the same services as the CLI register."""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from typing import Any, Callable, Iterable

from ..core.localization import COUNTRY_PROFILES
from ..core.security import (
    APPROVERS,
    OPERATORS,
    STAFF,
    WEB_SESSION_MINUTES,
    AccessDenied,
    Role,
    SecurityError,
    SessionToken,
    decode_token,
    encode_token,
)
from ..peripherals.payment_driver import SimulatedPaymentTerminal
from ..provisioning.touch import TARGETS, calibration_command, calibration_matrix
from .cart import Cart, Discount
from .payments import Tender, clean_reference
from .reports import x_report
from .register import Shift
from .services import upi_payment_rows
from .waystation_state import WayStationState

# The display role may read kitchen screens and bump orders, nothing else.
ALL_ROLES = (*STAFF, Role.DISPLAY)
TOUCH_ROLES = (Role.TECHNICIAN, Role.ADMIN)
NODE_ROLES = (Role.TECHNICIAN, Role.SUPERVISOR, Role.ADMIN)
MAX_TEXT = 200


class LoginThrottled(Exception):
    """Too many failed logins; try again later."""


class LoginThrottle:
    """Limits failed logins per client and user name, and per client in total."""

    USER_LIMIT = 5
    CLIENT_LIMIT = 30
    WINDOW_SEC = 300

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def reserve(self, client: str, username: str) -> None:
        """Count an attempt before the password check, so parallel guesses cannot pass the limit."""
        now = time.monotonic()
        with self._lock:
            for key in [k for k, times in self._attempts.items() if times[-1] < now - self.WINDOW_SEC]:
                del self._attempts[key]
            mine = {key: self._attempts.get(key, ()) for key in ((client, username), (client, ""))}
            recent = {key: sum(t >= now - self.WINDOW_SEC for t in times) for key, times in mine.items()}
            if recent[client, username] >= self.USER_LIMIT or recent[client, ""] >= self.CLIENT_LIMIT:
                raise LoginThrottled("Too many failed logins. Wait 5 minutes.")
            for key in mine:
                self._attempts[key].append(now)

    def succeed(self, client: str, username: str) -> None:
        """Forget this user's failures and do not count the successful attempt."""
        with self._lock:
            self._attempts.pop((client, username), None)
            total = self._attempts.get((client, ""))
            if total:
                total.pop()
                if not total:
                    del self._attempts[client, ""]


@dataclass(frozen=True)
class Request:
    """One authenticated API call. token is None only for the login route."""

    client: str
    token: SessionToken | None
    query: dict[str, str]
    body: dict[str, Any]


def _get(data: dict[str, Any], name: str, kind: type, default: Any = ...) -> Any:
    """Return a typed field of client input, or raise ValueError. bool is not accepted as int."""
    value = data.get(name, default)
    if value is ...:
        raise ValueError(f"'{name}' is required.")
    if value is default:
        return value
    if type(value) is not kind:
        raise ValueError(f"'{name}' has the wrong type.")
    if kind is str and len(value) > MAX_TEXT:
        raise ValueError(f"'{name}' is too long.")
    return value


def _records(data: dict[str, Any], name: str) -> list[dict[str, Any]]:
    records = _get(data, name, list)
    if not all(isinstance(record, dict) for record in records):
        raise ValueError(f"'{name}' has the wrong type.")
    return records


def _discount(data: dict[str, Any] | None) -> Discount | None:
    if not data:
        return None
    if "percent_bps" in data:
        return Discount.percent(_get(data, "percent_bps", int))
    return Discount.fixed(_get(data, "paise", int))


class WebApi:
    """Routes API calls to the register, kitchen, report, and monitoring services."""

    def __init__(self, state: WayStationState) -> None:
        self._state = state
        self._services = state.services
        self._throttle = LoginThrottle()
        # The till has one drawer and one payment terminal, so register changes run one at a time.
        self._till_lock = threading.Lock()
        self.routes: dict[tuple[str, str], tuple[Iterable[Role], Callable[[Request], dict[str, Any]]]] = {
            ("GET", "/api/me"): (ALL_ROLES, self._me),
            ("GET", "/api/users"): ((Role.ADMIN,), self._list_users),
            ("POST", "/api/users"): ((Role.ADMIN,), self._add_user),
            ("POST", "/api/users/status"): ((Role.ADMIN,), self._set_user_status),
            ("POST", "/api/users/password"): ((Role.ADMIN,), self._reset_user_password),
            ("GET", "/api/localization"): (STAFF, self._get_localization),
            ("POST", "/api/localization"): ((Role.ADMIN,), self._set_localization),
            ("GET", "/api/catalog"): (OPERATORS, self._catalog),
            ("GET", "/api/shift"): (OPERATORS, self._shift),
            ("POST", "/api/shift/open"): (OPERATORS, self._locked(self._open_shift)),
            ("POST", "/api/shift/close"): (OPERATORS, self._locked(self._close_shift)),
            ("POST", "/api/cart/price"): (OPERATORS, self._price),
            ("GET", "/api/sales"): (OPERATORS, self._find_sale),
            ("POST", "/api/sales"): (OPERATORS, self._locked(self._sell)),
            ("POST", "/api/returns"): (OPERATORS, self._locked(self._return)),
            ("GET", "/api/returns/pending"): (OPERATORS, self._pending_returns),
            ("POST", "/api/returns/confirm"): (OPERATORS, self._locked(self._confirm_refunds)),
            ("POST", "/api/returns/cancel"): (OPERATORS, self._locked(self._cancel_return)),
            ("POST", "/api/payments/upi-qr"): (OPERATORS, self._upi_qr),
            ("POST", "/api/voids"): (OPERATORS, self._locked(self._void)),
            ("POST", "/api/cash"): (OPERATORS, self._locked(self._move_cash)),
            ("POST", "/api/cash/open-drawer"): (OPERATORS, self._locked(self._open_drawer_manual)),
            ("GET", "/api/stock"): (OPERATORS, self._stock),
            ("POST", "/api/stock/adjust"): (APPROVERS, self._adjust_stock),
            ("GET", "/api/kitchen"): (ALL_ROLES, self._kitchen),
            ("GET", "/api/reports/x"): (APPROVERS, self._x_report),
            ("GET", "/api/reports/z"): (APPROVERS, self._z_report),
            ("GET", "/api/nodes"): (STAFF, lambda request: {"nodes": state.get_nodes()}),
            ("POST", "/api/nodes/heartbeat"): (NODE_ROLES, self._heartbeat),
            ("GET", "/api/touch/calibration"): (TOUCH_ROLES, lambda request: {"targets": [list(t) for t in TARGETS]}),
            ("POST", "/api/touch/calibration"): (TOUCH_ROLES, self._touch_calibration),
            ("POST", "/api/workflows/execute"): (ALL_ROLES, self._workflow),
        }

    def _locked(self, handler: Callable[[Request], dict[str, Any]]) -> Callable[[Request], dict[str, Any]]:
        def run(request: Request) -> dict[str, Any]:
            with self._till_lock:
                return handler(request)

        return run

    # --- login ----------------------------------------------------------------

    def login(self, client: str, body: dict[str, Any]) -> dict[str, Any]:
        """Check a password and return a bearer token."""
        token = self._check_password(client, body)
        return {"token": encode_token(token), "username": token.username, "role": token.role.value}

    def token_from_header(self, header: str) -> SessionToken:
        """Return the valid session token of an Authorization header, or raise SecurityError."""
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer" or not value:
            raise SecurityError("Log in first.")
        token = decode_token(value.strip())
        self._services.auth.verify_token(token)
        return token

    def _check_password(self, client: str, body: dict[str, Any]) -> SessionToken:
        username, password = _get(body, "username", str), _get(body, "password", str)
        self._throttle.reserve(client, username)
        try:
            token = self._services.auth.authenticate(username, password, WEB_SESSION_MINUTES)
        except SecurityError:
            self._services.audit.record("web", "login_failed", f"user={username} client={client}", level="WARNING")
            raise
        self._throttle.succeed(client, username)
        return token

    def _approval(self, request: Request) -> SessionToken | None:
        approver = _get(request.body, "approver", dict, None)
        if not approver:
            return None
        try:
            return self._check_password(request.client, approver)
        except SecurityError as exc:  # 401 would tell the browser that the cashier's own session ended.
            raise AccessDenied(f"Supervisor login failed: {exc}") from exc

    # --- register ---------------------------------------------------------------

    def _me(self, request: Request) -> dict[str, Any]:
        return {
            "username": request.token.username,
            "role": request.token.role.value,
            "terminal_id": self._services.config.terminal_id,
            "business_date": self._state.business_date,
            "localization": self._services.localization.current().to_dict(),
            "payment_mode": "terminal" if self._services.payment_terminal.confirms_payments else "manual",
            "payments_simulated": isinstance(self._services.payment_terminal, SimulatedPaymentTerminal),
        }

    def _list_users(self, request: Request) -> dict[str, Any]:
        return {"users": self._services.auth.list_users()}

    def _add_user(self, request: Request) -> dict[str, Any]:
        username = _get(request.body, "username", str).strip()
        password = _get(request.body, "password", str)
        role = Role(_get(request.body, "role", str))
        if len(password) < 8:
            raise ValueError("The password must have at least 8 characters.")
        if self._services.auth.user_exists(username):
            raise ValueError(f"User {username} already exists.")
        self._services.auth.register_user(username, password, role)
        self._services.audit.record(request.token.username, "user_added", f"user={username} role={role.value}")
        return {"username": username, "role": role.value, "active": True}

    def _set_user_status(self, request: Request) -> dict[str, Any]:
        username = _get(request.body, "username", str).strip()
        active = _get(request.body, "active", bool)
        if not active and username == request.token.username:
            raise ValueError("An admin cannot disable their own account.")
        if active:
            self._services.auth.enable_user(username)
            self._services.audit.record(request.token.username, "user_enabled", f"user={username}")
        else:
            self._services.auth.deactivate_user(username)
            self._services.audit.record(request.token.username, "user_disabled", f"user={username}")
        return {"username": username, "active": active}

    def _reset_user_password(self, request: Request) -> dict[str, Any]:
        username = _get(request.body, "username", str).strip()
        password = _get(request.body, "password", str)
        if len(password) < 8:
            raise ValueError("The password must have at least 8 characters.")
        self._services.auth.reset_password(username, password)
        self._services.audit.record(request.token.username, "user_password_reset", f"user={username}")
        return {"username": username, "reset": True}

    def _get_localization(self, request: Request) -> dict[str, Any]:
        return {
            **self._services.localization.current().to_dict(),
            "countries": {code: profile.to_dict() for code, profile in COUNTRY_PROFILES.items()},
        }

    def _set_localization(self, request: Request) -> dict[str, Any]:
        country = _get(request.body, "country", str)
        raw_fields = _get(request.body, "fields", dict, {})
        fields = {str(k): _get(raw_fields, str(k), str, "") for k in raw_fields}
        saved = self._services.localization.configure(country, fields)
        self._services.audit.record(request.token.username, "store_localization", f"country={saved.country_code}")
        return {"localization": saved.to_dict()}

    def _catalog(self, request: Request) -> dict[str, Any]:
        return {"products": [asdict(product) for product in self._services.catalog.list_products()]}

    def _shift(self, request: Request) -> dict[str, Any]:
        shift = self._services.shifts.get_open_shift()
        if shift is None:
            return {"shift": None, "business_date": self._state.business_date}
        # No expected cash here: the cashier counts first.
        return {"shift": {"operator": shift.operator, "business_date": shift.business_date}}

    def _require_shift(self) -> Shift:
        shift = self._services.shifts.get_open_shift()
        if shift is None:
            raise RuntimeError("Open a shift first.")
        return shift

    def _open_shift(self, request: Request) -> dict[str, Any]:
        default_float = self._services.config.default_opening_float_paise
        self._services.shifts.open_shift(
            request.token,
            _get(request.body, "business_date", str, self._state.business_date),
            _get(request.body, "opening_float_paise", int, default_float),
        )
        return self._shift(request)

    def _close_shift(self, request: Request) -> dict[str, Any]:
        counted = _get(request.body, "counted_cash_paise", int)
        report = self._services.shifts.close_shift(request.token, counted)
        return {
            "sale_count": report.committed_sale_count,
            "sales_paise": report.shift_total_paise,
            "returns_paise": report.shift_return_paise,
            "expected_cash_paise": report.expected_cash_paise,
            "counted_cash_paise": report.counted_cash_paise,
            "variance_paise": report.variance_paise,
        }

    def _cart(self, body: dict[str, Any]) -> Cart:
        cart = Cart.for_store(self._services.localization.current())
        for line in _records(body, "lines"):
            product = self._services.catalog.get_product(_get(line, "sku", str))
            modifiers = [product.modifier(str(m)) for m in _get(line, "modifiers", list, None) or []]
            line_id = cart.add_item(product, _get(line, "quantity", int), modifiers)
            discount = _discount(_get(line, "discount", dict, None))
            if discount:
                cart.discount_line(line_id, discount)
        discount = _discount(_get(body, "discount", dict, None))
        if discount:
            cart.discount_order(discount)
        return cart

    def _price(self, request: Request) -> dict[str, Any]:
        cart = self._cart(request.body)
        return {
            "lines": [{**line.as_record(), "total_paise": line.total_paise} for line in cart.priced_lines()],
            "discount_paise": cart.discount_paise,
            "subtotal_paise": cart.subtotal_paise,
            "tax_paise": cart.tax_paise,
            "round_off_paise": cart.round_off_paise,
            "total_paise": cart.total_paise,
        }

    def _sell(self, request: Request) -> dict[str, Any]:
        cart = self._cart(request.body)
        expected = _get(request.body, "expected_total_paise", int, None)
        if expected is not None and expected != cart.total_paise:
            raise RuntimeError("Prices have changed. Check the new total.")
        tenders = [
            Tender(_get(t, "type", str), _get(t, "amount_paise", int), _get(t, "reference", str, "")) for t in _records(request.body, "tenders")
        ]
        receipt = self._services.sales.complete_sale(
            request.token,
            self._require_shift(),
            cart,
            tenders,
            _get(request.body, "idempotency_key", str),
            approval=self._approval(request),
        )
        return asdict(receipt)

    def _find_sale(self, request: Request) -> dict[str, Any]:
        return self._services.returns.returnable(_get(request.query, "invoice", str))

    def _return(self, request: Request) -> dict[str, Any]:
        quantities = _get(request.body, "quantities", dict)
        note = self._services.returns.return_items(
            request.token,
            self._require_shift(),
            _get(request.body, "invoice_no", str),
            {line_id: _get(quantities, line_id, int) for line_id in quantities},
            _get(request.body, "reason", str),
            _get(request.body, "idempotency_key", str),
            approval=self._approval(request),
        )
        return asdict(note)

    def _pending_returns(self, request: Request) -> dict[str, Any]:
        returns = self._services.returns.pending_returns()
        return {"returns": [{**item, "refunds_due": [asdict(due) for due in item["refunds_due"]]} for item in returns]}

    def _confirm_refunds(self, request: Request) -> dict[str, Any]:
        references = _get(request.body, "references", dict)
        note = self._services.returns.confirm_refunds(
            request.token,
            _get(request.body, "return_id", str),
            {refund_id: _get(references, refund_id, str) for refund_id in references},
        )
        return asdict(note)

    def _cancel_return(self, request: Request) -> dict[str, Any]:
        self._services.returns.cancel_return(
            request.token, _get(request.body, "return_id", str), approval=self._approval(request)
        )
        return {"status": "cancelled"}

    def _upi_qr(self, request: Request) -> dict[str, Any]:
        store = self._services.localization.current()
        rows = upi_payment_rows(
            store, _get(request.body, "amount_paise", int), clean_reference(_get(request.body, "idempotency_key", str))
        )
        return {"rows": rows, "upi_id": store.upi_id}

    def _void(self, request: Request) -> dict[str, Any]:
        note = self._services.returns.void_sale(
            request.token,
            self._require_shift(),
            _get(request.body, "invoice_no", str),
            _get(request.body, "reason", str),
            _get(request.body, "idempotency_key", str),
            approval=self._approval(request),
        )
        return asdict(note)

    def _move_cash(self, request: Request) -> dict[str, Any]:
        self._services.cash.record(
            request.token,
            self._require_shift(),
            _get(request.body, "type", str),
            _get(request.body, "amount_paise", int),
            _get(request.body, "reason", str),
            _get(request.body, "idempotency_key", str),
            approval=self._approval(request),
        )
        return {"status": "recorded"}

    def _open_drawer_manual(self, request: Request) -> dict[str, Any]:
        approver = self._services.cash.open_drawer_manual(
            request.token,
            self._services.drawer,
            _get(request.body, "reason", str),
            approval=self._approval(request),
        )
        return {"status": "opened", "approved_by": approver}

    def _stock(self, request: Request) -> dict[str, Any]:
        items = self._services.inventory.list_stock()
        return {"items": [{**asdict(item), "low": item.on_hand <= item.low_threshold} for item in items]}

    def _adjust_stock(self, request: Request) -> dict[str, Any]:
        on_hand = self._services.inventory.adjust(
            request.token,
            _get(request.body, "sku", str),
            _get(request.body, "change", int),
            _get(request.body, "reason", str),
        )
        return {"on_hand": on_hand}

    # --- kitchen, reports, monitoring -------------------------------------------

    def _kitchen(self, request: Request) -> dict[str, Any]:
        return {"orders": self._services.kitchen.orders(_get(request.query, "screen", str, "KVS"))}

    def _x_report(self, request: Request) -> dict[str, Any]:
        return x_report(self._services.db, self._require_shift().shift_id)

    def _z_report(self, request: Request) -> dict[str, Any]:
        return self._state.stored_z_report(_get(request.query, "date", str))

    def _heartbeat(self, request: Request) -> dict[str, Any]:
        config = self._services.config
        body = request.body
        terminal_id = _get(body, "terminal_id", str)
        fields = {
            "terminal_id": terminal_id.replace("-", ""),
            "store_id": _get(body, "store_id", str, config.store_id),
            "market": _get(body, "market", str, config.market),
            "role": _get(body, "role", str, "POS"),
            "status": _get(body, "status", str, "online"),
        }
        for name, value in fields.items():
            if not value.isalnum():
                raise ValueError(f"'{name}' must contain only letters and digits.")
        ip_address = str(ipaddress.ip_address(_get(body, "ip_address", str)))
        self._state.upsert_heartbeat(**{**fields, "terminal_id": terminal_id}, ip_address=ip_address)
        return {"status": "recorded"}

    def _touch_calibration(self, request: Request) -> dict[str, Any]:
        """Calculate a correction and return the command that applies it. Nothing is applied here.

        The screen may belong to another machine, and this service has no root rights.
        """
        device = _get(request.body, "device", str)
        matrix = calibration_matrix(_get(request.body, "points", list))
        command = calibration_command(device, matrix)
        if _get(request.body, "accept", bool, False):
            self._services.audit.record(
                request.token.username, "touch_calibration", f"client={request.client} command={command}"
            )
        return {"matrix": list(matrix), "command": command}

    def _workflow(self, request: Request) -> dict[str, Any]:
        params = _get(request.body, "params", dict, None) or {}
        return self._state.execute_workflow(request.token, _get(request.body, "workflow", str), params)

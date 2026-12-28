"""WayStation node tracking, business date, and manager workflows."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from ..core.security import APPROVERS, KITCHEN_ROLES, STAFF, Role, SessionToken
from ..peripherals.fiscal_manager import FiscalManager, z_report_as_dict
from .services import RegisterServices

BUSINESS_DATE_KEY = "business_date"
AUTO_BUSINESS_DAY_KEY = "auto_business_day"
OFFLINE_AFTER = timedelta(minutes=2)
MAX_AUDIT_ROWS = 500

Workflow = Callable[[SessionToken, dict[str, Any]], dict[str, Any]]


class WayStationState:
    """Shared state of the monitoring server, stored in the database so that a restart keeps it."""

    def __init__(self, services: RegisterServices, fiscal: FiscalManager) -> None:
        self.services = services
        self._db = services.db
        self._audit = services.audit
        self._fiscal = fiscal
        self._workflows: dict[str, tuple[Iterable[Role], Workflow]] = {
            "GetNodeStatusList": (STAFF, self._node_status),
            "FilterAuditLogs": ((*APPROVERS, Role.TECHNICIAN), self._audit_logs),
            "ToggleAutoBusinessDay": (APPROVERS, self._toggle_auto_business_day),
            "OpenBusinessDay": (APPROVERS, self._open_business_day),
            "CloseBusinessDay": (APPROVERS, self._close_business_day),
            "BumpOrder": (KITCHEN_ROLES, self._bump_order),
        }

    # --- business date --------------------------------------------------------

    @property
    def business_date(self) -> str:
        """The open shift's date; else today in the store's time zone if automatic; else the chosen date."""
        shift = self.services.shifts.get_open_shift()
        if shift is not None:
            return shift.business_date
        today = datetime.now(ZoneInfo(self.services.config.timezone)).date().isoformat()
        return today if self.auto_business_day else self._load(BUSINESS_DATE_KEY) or today

    @property
    def auto_business_day(self) -> bool:
        return self._load(AUTO_BUSINESS_DAY_KEY) == "1"

    def _load(self, key: str) -> str | None:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _save(self, key: str, value: str) -> None:
        with self._db.transaction(immediate=True) as conn:
            conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)", (key, value))

    def _date_param(self, params: dict[str, Any]) -> str:
        value = params.get("business_date") or self.business_date
        if not isinstance(value, str):
            raise ValueError("The business date must be text in the form YYYY-MM-DD.")
        return date.fromisoformat(value).isoformat()

    def stored_z_report(self, business_date: str) -> dict[str, Any]:
        """Return an issued Z-report. It never issues one."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT xml_payload FROM fiscal_z_reports WHERE terminal_id = ? AND business_date = ?",
                (self.services.config.terminal_id, date.fromisoformat(business_date).isoformat()),
            ).fetchone()
        if not row:
            raise ValueError(f"No Z-report was issued for {business_date}.")
        return z_report_as_dict(row["xml_payload"])

    # --- nodes ------------------------------------------------------------------

    def upsert_heartbeat(
        self, terminal_id: str, store_id: str, market: str, role: str, ip_address: str, status: str
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        business_date = self.business_date
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO terminals
                (terminal_id, store_id, market, role, ip_address, image_version, status, business_date, last_heartbeat)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    terminal_id,
                    store_id,
                    market,
                    role,
                    ip_address,
                    self.services.config.image_version,
                    status,
                    business_date,
                    now,
                ),
            )

    def get_nodes(self) -> list[dict[str, Any]]:
        """Return all nodes. A node without a recent heartbeat is offline; this terminal is online."""
        config = self.services.config
        self.upsert_heartbeat(
            config.terminal_id, config.store_id, config.market, config.device_role, config.ip_address, "online"
        )
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT terminal_id, store_id, market, role, ip_address, status, business_date, last_heartbeat "
                "FROM terminals ORDER BY terminal_id"
            ).fetchall()
        oldest = (datetime.now(timezone.utc) - OFFLINE_AFTER).isoformat()
        return [{**dict(row), "status": row["status"] if row["last_heartbeat"] >= oldest else "offline"} for row in rows]

    # --- workflows --------------------------------------------------------------

    def execute_workflow(self, token: SessionToken, name: str, params: dict[str, Any]) -> dict[str, Any]:
        """Run a named workflow if the user's role allows it."""
        if name not in self._workflows:
            raise ValueError(f"Unknown workflow: {name}")
        roles, workflow = self._workflows[name]
        self.services.auth.verify_token(token, required_roles=roles)
        return {"workflow": name, **workflow(token, params)}

    def _node_status(self, token: SessionToken, params: dict[str, Any]) -> dict[str, Any]:
        return {"business_date": self.business_date, "nodes": self.get_nodes()}

    def _audit_logs(self, token: SessionToken, params: dict[str, Any]) -> dict[str, Any]:
        level, limit = params.get("level"), params.get("limit", 50)
        if type(limit) is not int or not 1 <= limit <= MAX_AUDIT_ROWS or not isinstance(level, (str, type(None))):
            raise ValueError(f"The limit must be 1 to {MAX_AUDIT_ROWS} and the level must be text.")
        return {"logs": self._audit.query(level=level, limit=limit)}

    def _toggle_auto_business_day(self, token: SessionToken, params: dict[str, Any]) -> dict[str, Any]:
        enabled = not self.auto_business_day
        self._save(AUTO_BUSINESS_DAY_KEY, "1" if enabled else "0")
        self._audit.record(token.username, "toggle_auto_business_day", f"enabled={enabled}")
        return {"auto_business_day": enabled}

    def _open_business_day(self, token: SessionToken, params: dict[str, Any]) -> dict[str, Any]:
        new_date = self._date_param(params)
        if self.services.shifts.get_open_shift() is not None:
            raise RuntimeError("Close the open shift before changing the business date.")
        with self._db.transaction() as conn:
            closed = conn.execute(
                "SELECT 1 FROM fiscal_z_reports WHERE terminal_id = ? AND business_date = ?",
                (self.services.config.terminal_id, new_date),
            ).fetchone()
        if closed:
            raise ValueError(f"Business date {new_date} is closed: its Z-report has been issued.")
        self._save(BUSINESS_DATE_KEY, new_date)
        self._audit.record(token.username, "open_business_day", f"business_date={new_date}")
        return {"business_date": self.business_date}

    def _close_business_day(self, token: SessionToken, params: dict[str, Any]) -> dict[str, Any]:
        closed_date = self._date_param(params)
        report = z_report_as_dict(self._fiscal.end_of_day(closed_date))
        self._audit.record(token.username, "close_business_day", f"business_date={closed_date}")
        return {"business_date": closed_date, "report": report}

    def _bump_order(self, token: SessionToken, params: dict[str, Any]) -> dict[str, Any]:
        order_id = str(params.get("order_id", ""))
        return {"order_id": order_id, "status": self.services.kitchen.bump(token, order_id, str(params.get("from_status", "")))}

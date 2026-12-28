"""Provisioning orchestration engine with SQLite run tracking."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from .models import DeviceProfile
from .os_commands import OsCommands
from .plugins import (
    REBOOT_FLAG,
    DisplayPlugin,
    DomainTrustPlugin,
    IdentityPlugin,
    NetworkPlugin,
    ProvisioningContext,
    ProvisioningPlugin,
    SecurityPolicyPlugin,
    ServiceOrchestrationPlugin,
    current_boot_id,
)


@dataclass
class ProvisioningResult:
    """Outcome of a provisioning run."""

    run_id: str
    terminal_id: str
    status: str
    reboot_required: bool
    step_results: list[dict[str, str]] = field(default_factory=list)


class ProvisioningEngine:
    """Executes ordered provisioning plugins for a DeviceProfile."""

    def __init__(
        self, db: DatabaseManager, audit: AuditLogger, work_dir: Path, os_commands: OsCommands | None = None
    ) -> None:
        """Without os_commands every OS change is a dry run."""
        self._os = os_commands or OsCommands()
        self._db = db
        self._audit = audit
        self._work_dir = work_dir
        self._plugins: dict[str, ProvisioningPlugin] = {}
        for plugin in (
            NetworkPlugin(),
            DisplayPlugin(),
            IdentityPlugin(),
            DomainTrustPlugin(),
            SecurityPolicyPlugin(),
            ServiceOrchestrationPlugin(),
        ):
            self.register_plugin(plugin)

    def register_plugin(self, plugin: ProvisioningPlugin) -> None:
        """Register or override a provisioning plugin by name."""
        self._plugins[plugin.name] = plugin

    def execute(self, profile: DeviceProfile) -> ProvisioningResult:
        """Start a new run of all tasks in the profile, in order, halting on critical failures.

        Each finished step is saved, so resume() can continue after a reboot or a failure.
        """
        run_id = str(uuid.uuid4())
        with self._db.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE provisioning_runs SET status = 'abandoned' WHERE status IN ('running', 'failed')"
            )
            conn.execute(
                """
                INSERT INTO provisioning_runs
                (run_id, terminal_id, profile_name, status, reboot_required, started_at, details_json, profile_json,
                 applied_os)
                VALUES (?, ?, ?, 'running', 0, ?, '[]', ?, ?)
                """,
                (
                    run_id,
                    profile.terminal_id,
                    profile.profile_name,
                    datetime.now(timezone.utc).isoformat(),
                    json.dumps(asdict(profile)),
                    int(self._os.apply),
                ),
            )
        return self._run(run_id, profile, [], reboot_required=False)

    def resume(self) -> ProvisioningResult | None:
        """Continue the unfinished run from its first incomplete step, or return None if there is none.

        Also removes reboot.flag once the machine has restarted and no step is left.
        Raises ValueError if the run was a dry run and this one is not, or the other way round:
        the finished steps of a dry run changed nothing, and a dry run cannot finish a real one.
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM provisioning_runs WHERE status IN ('running', 'failed') AND profile_json IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        restarted = self._restarted_since_flag()
        flag = self._work_dir / REBOOT_FLAG
        if row is None:
            if restarted:
                flag.unlink()
            return None
        if bool(row["applied_os"]) != self._os.apply:
            if row["applied_os"]:
                raise ValueError("The unfinished run changes this machine. Resume it with --apply-os.")
            raise ValueError("The unfinished run is a dry run. Start again with provision --apply-os.")
        profile = DeviceProfile.from_dict(json.loads(row["profile_json"]))
        # A failed critical step runs again. A failed optional step was finished and stays as it is.
        critical = {task.plugin for task in profile.tasks if task.critical}
        done = [
            step for step in json.loads(row["details_json"]) if step["status"] == "ok" or step["plugin"] not in critical
        ]
        result = self._run(row["run_id"], profile, done, reboot_required=flag.exists() and not restarted)
        if restarted and result.status == "completed" and not result.reboot_required:
            flag.unlink()
        return result

    def _restarted_since_flag(self) -> bool:
        """Return whether reboot.flag exists and was written before the current boot."""
        flag = self._work_dir / REBOOT_FLAG
        if not flag.exists():
            return False
        lines = flag.read_text(encoding="utf-8").splitlines()
        flagged_boot = lines[1] if len(lines) > 1 else ""
        return not flagged_boot or flagged_boot != current_boot_id()

    def _run(
        self, run_id: str, profile: DeviceProfile, done: list[dict[str, str]], reboot_required: bool
    ) -> ProvisioningResult:
        ctx = ProvisioningContext(
            profile=profile, work_dir=self._work_dir, os=self._os, reboot_required=reboot_required
        )
        steps = list(done)
        finished = {step["plugin"] for step in done}
        status = "completed"
        for task in sorted(profile.tasks, key=lambda t: t.order):
            if task.plugin in finished:
                continue
            step = self._run_step(task.plugin, ctx)
            steps.append(step)
            if step["status"] == "failed" and task.critical:
                status = "failed"
                break
            self._save(run_id, "running", ctx.reboot_required, steps)
        self._save(run_id, status, ctx.reboot_required, steps)
        if status == "completed":
            self._register_terminal(profile)
        return ProvisioningResult(
            run_id=run_id,
            terminal_id=profile.terminal_id,
            status=status,
            reboot_required=ctx.reboot_required,
            step_results=steps,
        )

    def _run_step(self, name: str, ctx: ProvisioningContext) -> dict[str, str]:
        plugin = self._plugins.get(name)
        if plugin is None:
            return {"plugin": name, "status": "failed", "message": f"Unknown plugin '{name}'"}
        try:
            summary = plugin.apply(ctx)
        except Exception as exc:
            self._audit.record("provisioning", f"plugin.{name}", str(exc), level="ERROR")
            return {"plugin": name, "status": "failed", "message": str(exc)}
        self._audit.record("provisioning", f"plugin.{name}", summary)
        return {"plugin": name, "status": "ok", "message": summary}

    def _save(self, run_id: str, status: str, reboot_required: bool, steps: list[dict[str, str]]) -> None:
        completed_at = None if status == "running" else datetime.now(timezone.utc).isoformat()
        with self._db.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE provisioning_runs SET status = ?, reboot_required = ?, completed_at = ?, details_json = ? "
                "WHERE run_id = ?",
                (status, int(reboot_required), completed_at, json.dumps(steps), run_id),
            )

    def _register_terminal(self, profile: DeviceProfile) -> None:
        now = datetime.now(timezone.utc)
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO terminals
                (terminal_id, store_id, market, role, ip_address, image_version, status, business_date, last_heartbeat)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile.terminal_id,
                    profile.store_id,
                    profile.market,
                    profile.device_role,
                    profile.network.ip_address,
                    "1.0.0",
                    "provisioned",
                    now.strftime("%Y-%m-%d"),
                    now.isoformat(),
                ),
            )

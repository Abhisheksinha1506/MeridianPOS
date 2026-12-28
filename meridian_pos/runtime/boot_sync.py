"""Boot-time Back-Office synchronization and diagnostic upload orchestrator."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger, collect_diagnostics
from ..core.security import SecurityError
from ..core.signing import sign_manifest, verify_manifest
from .catalog import CatalogRepository

STORE_CONFIG = "STORE_CONFIG"
GLOBAL_FOLDER = "Global_Config"
MANIFEST_NAME = "manifest.json"
MANIFEST_KIND = "store_config"
CATALOG_NAME = "catalog.json"
VERSION_STATE_KEY = "store_share_version"


@dataclass(frozen=True)
class BootSyncResult:
    """Summary of startup synchronization actions."""

    terminal_id: str
    backoffice_ip: str
    diagnostics_uploaded: int
    configs_synced: int


def sign_store_share(share_root: Path, version: int, key: bytes) -> int:
    """Write a signed manifest for all files in STORE_CONFIG and return their number.

    Raise the version for each change. Terminals refuse a version older than the last one they applied.
    """
    root = share_root / STORE_CONFIG
    files = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path != root / MANIFEST_NAME
    }
    if version < 1 or not files:
        raise ValueError("The share needs a version of at least 1 and at least one file.")
    document = sign_manifest(MANIFEST_KIND, {"version": version, "files": files}, key)
    (root / MANIFEST_NAME).write_text(json.dumps(document, indent=2), encoding="utf-8")
    return len(files)


class BootSynchronizer:
    """Uploads diagnostics to the Back Office share and applies its signed configuration and catalog."""

    def __init__(self, config: StoreConfig, audit: AuditLogger, db: DatabaseManager, manifest_key: bytes) -> None:
        self._config = config
        self._audit = audit
        self._db = db
        self._key = manifest_key

    def run(
        self,
        bo_share_root: Path,
        local_runtime_dir: Path,
        diagnostic_sources: list[Path],
    ) -> BootSyncResult:
        """Upload local diagnostics and pull global + per-terminal configs.

        A file named catalog.json is also imported into the product catalog. Everything is verified
        first. Raises SecurityError, with nothing applied, if the share is unsigned, changed, or older.
        """
        device = f"{self._config.device_role}{self._config.device_number}"
        copied_diags = collect_diagnostics(diagnostic_sources, bo_share_root / "POSinfo" / device)

        try:
            version, files = self._verified_files(bo_share_root / STORE_CONFIG, device)
        except SecurityError as exc:
            self._audit.record("boot_sync", "sync_refused", str(exc), level="ERROR")
            raise
        if CATALOG_NAME in files:
            CatalogRepository(self._db).import_catalog(json.loads(files[CATALOG_NAME]))
        for name, content in files.items():
            target = local_runtime_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_bytes(content)
            temporary.replace(target)
        with self._db.transaction(immediate=True) as conn:
            conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)", (VERSION_STATE_KEY, str(version)))

        bo_ip = self._config.backoffice_ip
        self._audit.record(
            "boot_sync",
            "sync_complete",
            f"BO={bo_ip} version={version} uploaded={len(copied_diags)} synced={len(files)}",
        )
        return BootSyncResult(
            terminal_id=self._config.terminal_id,
            backoffice_ip=bo_ip,
            diagnostics_uploaded=len(copied_diags),
            configs_synced=len(files),
        )

    def _verified_files(self, root: Path, device: str) -> tuple[int, dict[str, bytes]]:
        """Return the version and the verified content of each file that applies to this terminal."""
        try:
            document = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SecurityError(f"The store share has no {MANIFEST_NAME}.") from exc
        except ValueError as exc:
            raise SecurityError(f"The store share {MANIFEST_NAME} is not valid JSON.") from exc
        payload = verify_manifest(MANIFEST_KIND, document, self._key)
        version = payload["version"]
        with self._db.transaction() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (VERSION_STATE_KEY,)).fetchone()
        if row and version < int(row["value"]):
            raise SecurityError(f"Store share version {version} is older than the applied version {row['value']}.")

        files: dict[str, bytes] = {}
        for folder in (GLOBAL_FOLDER, device):  # Terminal files replace global files with the same name.
            for name, expected in payload["files"].items():
                parts = PurePosixPath(name).parts
                if parts[0] != folder:
                    continue
                if ".." in parts or "\\" in name or len(parts) < 2:
                    raise SecurityError(f"Unsafe file name in the store share: {name}")
                try:
                    content = (root / name).read_bytes()
                except FileNotFoundError as exc:
                    raise SecurityError(f"The store share is incomplete: {name} is missing.") from exc
                if hashlib.sha256(content).hexdigest() != expected:
                    raise SecurityError(f"The store share file {name} was changed after signing.")
                files["/".join(parts[1:])] = content
        return version, files

"""Package verification, applicability filtering, staging, and ledger tracking."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import xml.etree.ElementTree as ET
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from ..core.config import StoreConfig
from ..core.database import DatabaseManager
from ..core.logging_audit import AuditLogger
from ..core.security import SecurityError
from ..core.signing import sign_manifest, verify_manifest
from .models import UpdatePackage, UpdateStatus

MANIFEST_NAME = "manifest.json"
PACKAGE_LIST_NAME = "packages.json"
MANIFEST_KIND = "update"
MANIFEST_LEDGER_ID = "MANIFEST"
VERSION_STATE_KEY = "update_manifest_version"


class _ChangedDuringCopy(Exception):
    pass


def sign_updates(source_dir: Path, version: int, key: bytes) -> int:
    """Sign the packages listed in packages.json, adding each file's SHA-256, and return their number.

    Raise the version for each change. Terminals refuse a manifest older than the last one they applied.
    """
    entries = json.loads((source_dir / PACKAGE_LIST_NAME).read_text(encoding="utf-8"))
    if version < 1 or not isinstance(entries, list) or not entries:
        raise ValueError(f"The update needs a version of at least 1 and packages in {PACKAGE_LIST_NAME}.")
    packages = []
    for entry in entries:
        package = UpdatePackage.from_dict({**entry, "sha256": UpdateManager.sha256_file(source_dir / entry["filename"])})
        packages.append(asdict(package))
    document = sign_manifest(MANIFEST_KIND, {"version": version, "packages": packages}, key)
    (source_dir / MANIFEST_NAME).write_text(json.dumps(document, indent=2), encoding="utf-8")
    return len(packages)


class UpdateManager:
    """Manages store package evaluation, SHA-256 verification, atomic staging, and ledger export."""

    def __init__(
        self,
        db: DatabaseManager,
        audit: AuditLogger,
        config: StoreConfig,
        staging_dir: Path,
        manifest_key: bytes | None = None,
    ) -> None:
        self._db = db
        self._audit = audit
        self._config = config
        self._staging_dir = staging_dir
        self._staging_dir.mkdir(parents=True, exist_ok=True)
        self._key = manifest_key

    @staticmethod
    def sha256_file(path: Path) -> str:
        """Compute lowercase SHA-256 hex digest of a package file."""
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest().lower()

    def apply_package(self, package: UpdatePackage, source_file: Path) -> UpdateStatus:
        """Evaluate eligibility, verify SHA-256, stage payload, and record outcome in SQLite."""
        eligible, reason = package.constraints.matches(
            self._config.market,
            self._config.device_role,
            self._config.image_version,
        )
        if not eligible:
            self._record_ledger(package, UpdateStatus.NOT_APPLICABLE, reason)
            return UpdateStatus.NOT_APPLICABLE

        if not source_file.is_file():
            self._record_ledger(package, UpdateStatus.FAILED, f"Missing package file: {source_file}")
            return UpdateStatus.FAILED

        actual_sha = self.sha256_file(source_file)
        if actual_sha != package.sha256.lower():
            msg = f"Checksum mismatch: expected {package.sha256.lower()}, got {actual_sha}"
            self._record_ledger(package, UpdateStatus.BAD_CHECKSUM, msg)
            self._audit.record("updates", "verify", msg, level="ERROR")
            return UpdateStatus.BAD_CHECKSUM

        if package.requires_reboot and self._shift_is_open():
            self._record_ledger(package, UpdateStatus.DEFERRED, "Waits until no shift is open")
            return UpdateStatus.DEFERRED

        try:
            self._stage(package, source_file)
        except _ChangedDuringCopy as exc:
            self._record_ledger(package, UpdateStatus.BAD_CHECKSUM, str(exc))
            self._audit.record("updates", "verify", str(exc), level="ERROR")
            return UpdateStatus.BAD_CHECKSUM
        except OSError as exc:
            self._record_ledger(package, UpdateStatus.FAILED, str(exc))
            self._audit.record("updates", "stage", str(exc), level="ERROR")
            return UpdateStatus.FAILED

        msg = f"Installed {package.filename} (v{package.version})"
        self._record_ledger(package, UpdateStatus.INSTALLED, msg)
        if package.requires_reboot:
            msg += "; reboot required"
        self._audit.record("updates", "install", msg)
        return UpdateStatus.INSTALLED

    def _stage(self, package: UpdatePackage, source_file: Path) -> None:
        """Copy the package next to the current copy, check it, then swap the two folders.

        The current copy stays in place, or is put back, if anything fails.
        """
        target = self._staging_dir / package.package_id
        incoming = self._staging_dir / f"{package.package_id}.new"
        backup = self._staging_dir / f"{package.package_id}.bak"
        if incoming.exists():
            shutil.rmtree(incoming)
        incoming.mkdir()
        try:
            shutil.copyfile(source_file, incoming / package.filename)
            if self.sha256_file(incoming / package.filename) != package.sha256.lower():
                raise _ChangedDuringCopy(f"{package.filename} changed while it was copied.")
            if target.exists():
                os.replace(target, backup)
            try:
                os.replace(incoming, target)
            except OSError:
                if backup.exists():
                    os.rename(backup, target)
                raise
        finally:
            shutil.rmtree(incoming, ignore_errors=True)
        shutil.rmtree(backup, ignore_errors=True)

    def _repair_staging(self) -> None:
        """Undo a swap that a crash interrupted, and remove leftovers."""
        for backup in self._staging_dir.glob("*.bak"):
            target = backup.with_suffix("")
            if target.exists():
                shutil.rmtree(backup)
            else:
                os.rename(backup, target)
        for incoming in self._staging_dir.glob("*.new"):
            shutil.rmtree(incoming)

    def _shift_is_open(self) -> bool:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM shifts WHERE terminal_id = ? AND status = 'open'", (self._config.terminal_id,)
            ).fetchone()
        return row is not None

    def check(self, source_dir: Path) -> dict[str, UpdateStatus]:
        """Verify the signed manifest in source_dir and stage its packages. Returns a status per package.

        Raises SecurityError, after logging it in the ledger as bad_checksum, if the manifest is
        missing its signature, changed, or older than the last one applied.
        Raises FileNotFoundError if there is no manifest.
        """
        text = (source_dir / MANIFEST_NAME).read_text(encoding="utf-8")
        try:
            version, packages = self._verified_packages(text)
        except SecurityError as exc:
            self._write_ledger(MANIFEST_LEDGER_ID, "", UpdateStatus.BAD_CHECKSUM, "", str(exc))
            self._audit.record("updates", "manifest_refused", str(exc), level="ERROR")
            raise
        self._repair_staging()
        results = {}
        for package in packages:
            if self._is_staged(package):
                results[package.package_id] = UpdateStatus.INSTALLED
            else:
                results[package.package_id] = self.apply_package(package, source_dir / package.filename)
        with self._db.transaction(immediate=True) as conn:
            conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)", (VERSION_STATE_KEY, str(version)))
        return results

    def _verified_packages(self, text: str) -> tuple[int, list[UpdatePackage]]:
        if self._key is None:
            raise SecurityError("No manifest key is configured.")
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise SecurityError("The update manifest is not valid JSON.") from exc
        payload = verify_manifest(MANIFEST_KIND, document, self._key)
        with self._db.transaction() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (VERSION_STATE_KEY,)).fetchone()
        if row and payload["version"] < int(row["value"]):
            raise SecurityError(f"Update manifest {payload['version']} is older than the applied {row['value']}.")
        return payload["version"], [UpdatePackage.from_dict(entry) for entry in payload["packages"]]

    def _is_staged(self, package: UpdatePackage) -> bool:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM update_ledger WHERE package_id = ? AND version = ? AND checksum = ? AND status = ?",
                (package.package_id, package.version, package.sha256, UpdateStatus.INSTALLED.value),
            ).fetchone()
        return row is not None and (self._staging_dir / package.package_id / package.filename).is_file()

    def _record_ledger(self, package: UpdatePackage, status: UpdateStatus, reason: str) -> None:
        self._write_ledger(package.package_id, package.version, status, package.sha256, reason)

    def _write_ledger(self, package_id: str, version: str, status: UpdateStatus, checksum: str, reason: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO update_ledger
                (package_id, version, status, checksum, reason, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (package_id, version, status.value, checksum, reason, now),
            )

    def export_xml_ledger(self) -> str:
        """Render the update ledger as a structured XML status report."""
        root = ET.Element("update_ledger", terminal_id=self._config.terminal_id)
        buckets = {
            UpdateStatus.INSTALLED.value: ET.SubElement(root, "installed"),
            UpdateStatus.NOT_APPLICABLE.value: ET.SubElement(root, "not_applicable"),
            UpdateStatus.FAILED.value: ET.SubElement(root, "failed"),
            UpdateStatus.BAD_CHECKSUM.value: ET.SubElement(root, "bad_checksum"),
            UpdateStatus.DEFERRED.value: ET.SubElement(root, "deferred"),
        }
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT package_id, version, status, checksum, reason, updated_at FROM update_ledger ORDER BY updated_at"
            ).fetchall()
        for row in rows:
            parent = buckets.get(row["status"], buckets[UpdateStatus.FAILED.value])
            ET.SubElement(
                parent,
                "package",
                package_id=row["package_id"],
                version=row["version"],
                checksum=row["checksum"],
                reason=row["reason"],
                updated_at=row["updated_at"],
            )
        return ET.tostring(root, encoding="unicode")

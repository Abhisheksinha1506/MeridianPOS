"""SQLite online backup, retention, and verified restore."""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .database import DatabaseManager
from .logging_audit import AuditLogger

_BACKUP_GLOB = "meridian_pos-*.db"
_SIDE_FILES = ("", "-wal", "-shm")


class BackupError(Exception):
    """Raised when a backup cannot be created, verified, or restored."""


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _verify(path: Path) -> None:
    if not path.is_file():
        raise BackupError(f"Backup not found: {path}")
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            has_sales = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sales'").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Backup {path} is damaged: {exc}") from exc
    if result != "ok" or not has_sales:
        raise BackupError(f"Backup {path} is not a sound MeridianPOS database.")


def _copy_database(source: Path, target: Path) -> None:
    src = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _require_not_in_use(path: Path) -> None:
    """Refuse a database that another connection has open. A damaged file counts as not in use."""
    conn = sqlite3.connect(path, timeout=0.5, isolation_level=None)
    try:
        conn.execute("PRAGMA locking_mode = EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            raise BackupError(f"Database {path} is in use. Stop MeridianPOS before restoring.") from exc
    except sqlite3.DatabaseError:
        pass
    finally:
        conn.close()


class BackupManager:
    """Creates verified backups of a live database and keeps the newest ones."""

    def __init__(self, db: DatabaseManager, audit: AuditLogger, backup_dir: Path, keep: int = 14) -> None:
        if keep < 1:
            raise ValueError("At least one backup must be kept.")
        self._db = db
        self._audit = audit
        self._dir = backup_dir
        self._keep = keep

    def create(self) -> Path:
        """Write and verify a new backup, then delete backups beyond the retention count."""
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        final = self._dir / f"meridian_pos-{_timestamp()}.db"
        partial = final.with_suffix(".partial")
        os.close(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            target = sqlite3.connect(partial)
            try:
                self._db.copy_to(target)
                target.execute("PRAGMA journal_mode = DELETE")
            finally:
                target.close()
            _verify(partial)
            partial.rename(final)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        for old in sorted(self._dir.glob(_BACKUP_GLOB))[: -self._keep]:
            old.unlink()
        self._audit.record("backup", "backup_created", final.name)
        return final

    @staticmethod
    def restore(backup: Path, target: Path) -> Path | None:
        """Replace target with a verified backup.

        The previous database files are kept beside target. Returns the path of that
        safety copy, or None if there was no previous database.
        Raises BackupError if the backup is damaged or target is in use.
        """
        _verify(backup)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            _require_not_in_use(target)
        staged = target.with_name(f"{target.name}.restoring")
        staged.unlink(missing_ok=True)
        os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        _copy_database(backup, staged)
        _verify(staged)

        safety_copy = None
        if target.exists():
            safety_copy = target.with_name(f"{target.name}.before-restore-{_timestamp()}")
            for suffix in _SIDE_FILES:
                source = Path(f"{target}{suffix}")
                if source.exists():
                    shutil.copy2(source, f"{safety_copy}{suffix}")
        for suffix in _SIDE_FILES[1:]:
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        os.replace(staged, target)
        return safety_copy

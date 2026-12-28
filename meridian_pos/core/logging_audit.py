"""Structured audit logging and terminal diagnostic bundle collection."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .database import DatabaseManager


LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def configure_file_logging(
    log_dir: Path,
    logger_name: str = "meridian_pos",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 12,
) -> RotatingFileHandler:
    """Add a rotating log file to the logger, or return the one that is already attached."""
    logger = logging.getLogger(logger_name)
    path = (log_dir / "meridian_pos.log").resolve()
    for handler in logger.handlers:
        if isinstance(handler, RotatingFileHandler) and handler.baseFilename == str(path):
            return handler
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logger.addHandler(file_handler)
    return file_handler


class AuditLogger:
    """Dual-sink logger writing structured records to Python logging and SQLite audit_logs."""

    def __init__(self, db: DatabaseManager, logger_name: str = "meridian_pos") -> None:
        self._db = db
        self._logger = logging.getLogger(logger_name)
        if not self._logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter(LOG_FORMAT))
            self._logger.addHandler(handler)
            self._logger.setLevel(logging.INFO)

    def record(self, actor: str, action: str, detail: str, level: str = "INFO") -> None:
        """Record an audit event in both the logger and the SQLite audit table."""
        now = datetime.now(timezone.utc).isoformat()
        lvl = level.upper()
        log_fn = getattr(self._logger, lvl.lower(), self._logger.info)
        log_fn("%s | %s | %s", actor, action, detail)

        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_logs (actor, action, level, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (actor, action, lvl, detail, now),
            )

    def query(self, level: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Retrieve recent audit events, optionally filtered by severity level."""
        sql = "SELECT id, actor, action, level, detail, created_at FROM audit_logs"
        params: list[Any] = []
        if level:
            sql += " WHERE level = ?"
            params.append(level.upper())
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        with self._db.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def prune(self, history_days: int) -> int:
        """Delete audit events older than history_days and return how many were deleted."""
        if history_days < 1:
            raise ValueError("Audit history must be at least one day.")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=history_days)).isoformat()
        with self._db.transaction(immediate=True) as conn:
            removed = conn.execute("DELETE FROM audit_logs WHERE created_at < ?", (cutoff,)).rowcount
        if removed:
            self.record("maintenance", "audit_pruned", f"Removed {removed} event(s) older than {history_days} days")
        return removed


def collect_diagnostics(source_files: list[Path], output_dir: Path) -> list[Path]:
    """Collect existing diagnostic files into a target directory (boot-sync upload helper)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for src in source_files:
        if src.is_file():
            dst = output_dir / src.name
            dst.write_bytes(src.read_bytes())
            copied.append(dst)
    manifest = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "files": [p.name for p in copied],
    }
    manifest_path = output_dir / "diagnostics_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return copied

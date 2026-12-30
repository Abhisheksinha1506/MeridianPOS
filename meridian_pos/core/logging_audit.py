"""Structured audit logging and terminal diagnostic bundle collection."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .database import DatabaseManager


# app_state key with the hash of the newest pruned event; the remaining chain continues from it.
CHAIN_ANCHOR_KEY = "audit_chain_anchor"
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


def _entry_hash(previous: str, *event: object) -> str:
    return hashlib.sha256(json.dumps([previous, *event]).encode("utf-8")).hexdigest()


def _chain_anchor(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (CHAIN_ANCHOR_KEY,)).fetchone()
    return row["value"] if row else ""


class AuditLogger:
    """Dual-sink logger writing structured records to Python logging and SQLite audit_logs.

    Each event holds a hash of itself and of the event before it, so verify_chain() finds an event that
    was changed, or removed from the middle. The chain has no key: it cannot reveal that the newest
    events were cut off, or that someone calculated the whole chain again.
    """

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

        with self._db.transaction(immediate=True) as conn:  # Two processes must not extend the same event.
            last = conn.execute("SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
            previous = (last["entry_hash"] if last else None) or _chain_anchor(conn)
            event_id = conn.execute(
                "INSERT INTO audit_logs (actor, action, level, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (actor, action, lvl, detail, now),
            ).lastrowid
            conn.execute(
                "UPDATE audit_logs SET entry_hash = ? WHERE id = ?",
                (_entry_hash(previous, event_id, actor, action, lvl, detail, now), event_id),
            )

    def verify_chain(self) -> tuple[int, int | None]:
        """Check the hash of every event. Returns (events checked, ID of the first wrong event or None).

        Events from before the chain was introduced have no hash and are not checked.
        """
        checked, previous = 0, None
        with self._db.transaction() as conn:
            for row in conn.execute("SELECT * FROM audit_logs ORDER BY id"):
                if row["entry_hash"] is None and previous is None:
                    continue
                if previous is None:
                    previous = _chain_anchor(conn)
                event = (row["id"], row["actor"], row["action"], row["level"], row["detail"], row["created_at"])
                if row["entry_hash"] != _entry_hash(previous, *event):
                    return checked, row["id"]
                previous = row["entry_hash"]
                checked += 1
        return checked, None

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
            # Remove only the oldest events in a row: a gap would break the hash chain.
            keep = conn.execute("SELECT MIN(id) FROM audit_logs WHERE created_at >= ?", (cutoff,)).fetchone()[0]
            newest = conn.execute(
                "SELECT id, entry_hash FROM audit_logs WHERE ? IS NULL OR id < ? ORDER BY id DESC LIMIT 1", (keep, keep)
            ).fetchone()
            removed = 0
            if newest:
                removed = conn.execute("DELETE FROM audit_logs WHERE id <= ?", (newest["id"],)).rowcount
                if newest["entry_hash"]:
                    conn.execute(
                        "INSERT OR REPLACE INTO app_state (key, value) VALUES (?, ?)",
                        (CHAIN_ANCHOR_KEY, newest["entry_hash"]),
                    )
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

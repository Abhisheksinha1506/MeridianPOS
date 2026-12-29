"""Core infrastructure for MeridianPOS: configuration, SQLite persistence, logging, and security."""

from .backup import BackupError, BackupManager
from .config import StoreConfig, load_store_config, resolve_backoffice_ip
from .database import DatabaseManager
from .logging_audit import AuditLogger, collect_diagnostics, configure_file_logging
from .security import (
    AllowlistedCommandRunner,
    AuthManager,
    DBAuthManager,
    Role,
    SecurityError,
    SessionToken,
    load_secret,
)
from .signing import client_tls_context, generate_manifest_keypair, server_tls_context, sign_manifest, verify_manifest

__all__ = [
    "AllowlistedCommandRunner",
    "AuditLogger",
    "AuthManager",
    "BackupError",
    "BackupManager",
    "DBAuthManager",
    "DatabaseManager",
    "Role",
    "SecurityError",
    "SessionToken",
    "StoreConfig",
    "client_tls_context",
    "collect_diagnostics",
    "configure_file_logging",
    "load_secret",
    "load_store_config",
    "resolve_backoffice_ip",
    "server_tls_context",
    "generate_manifest_keypair",
    "sign_manifest",
    "verify_manifest",
]

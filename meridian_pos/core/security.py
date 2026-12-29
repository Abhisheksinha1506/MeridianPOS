"""Authentication, RBAC, and SHA-256 allowlisted command execution."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Iterable

from . import windows_acl
from .database import DatabaseManager

IS_WINDOWS = sys.platform == "win32"


class SecurityError(Exception):
    """Raised on authentication, authorization, or allowlist violations."""


class AccessDenied(SecurityError):
    """Raised when a logged-in user's role does not allow an action."""


class Role(str, Enum):
    """Standard POS terminal operator and administration roles."""

    CASHIER = "cashier"
    SUPERVISOR = "supervisor"
    TECHNICIAN = "technician"
    ADMIN = "admin"
    DISPLAY = "display"  # Unattended kitchen and ready screens.


OPERATORS = (Role.CASHIER, Role.SUPERVISOR, Role.ADMIN)
APPROVERS = (Role.SUPERVISOR, Role.ADMIN)
STAFF = (*OPERATORS, Role.TECHNICIAN)
KITCHEN_ROLES = (*OPERATORS, Role.DISPLAY)

SESSION_MINUTES = 480
WEB_SESSION_MINUTES = 60
DISPLAY_SESSION_MINUTES = 960


@dataclass(frozen=True)
class SessionToken:
    """Signed short-lived operator session token."""

    username: str
    role: Role
    expires_at: str
    signature: str


def encode_token(token: SessionToken) -> str:
    """Return the token as text for an HTTP bearer header."""
    fields = [token.username, token.role.value, token.expires_at, token.signature]
    return base64.urlsafe_b64encode(json.dumps(fields).encode("utf-8")).decode("ascii")


def decode_token(text: str) -> SessionToken:
    """Read a bearer token. The caller must still verify it. Raises SecurityError if it is malformed."""
    try:
        username, role, expires_at, signature = json.loads(base64.urlsafe_b64decode(text.encode("ascii")))
        datetime.fromisoformat(expires_at)
        return SessionToken(str(username), Role(role), expires_at, str(signature).encode("ascii").decode())
    except (ValueError, TypeError) as exc:
        raise SecurityError("The session token is not valid. Log in again.") from exc


MIN_SECRET_LENGTH = 32


def _create_secret(path: Path) -> None:
    """Create a file that is private from the start and write a random secret through the same open file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        fd = windows_acl.create_private(path)
    else:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secrets.token_hex(32))
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise SecurityError(f"Secret file {path} could not be created: {exc}") from exc


def _require_private(path: Path) -> None:
    """Raise SecurityError if other users can access the file, or if that cannot be checked."""
    if not IS_WINDOWS:
        if path.stat().st_mode & 0o077:
            raise SecurityError(f"Secret file {path} is accessible to other users. Set its mode to 0600.")
        return
    try:
        exposed = windows_acl.exposes_to_others(windows_acl.read_sddl(path), windows_acl.service_account_sid())
    except OSError as exc:
        raise SecurityError(f"The permissions of secret file {path} could not be checked: {exc}") from exc
    if exposed:
        raise SecurityError(
            f"Secret file {path} is accessible to other users. Allow only SYSTEM, Administrators, "
            f"its owner, and the {windows_acl.SERVICE_ACCOUNT} account."
        )


def load_secret(env_name: str, path: Path, create: bool = False) -> bytes:
    """Load a secret from an environment variable or, if it is not set, from a private file.

    With create=True a missing file is created with a random secret, for its owner only: mode 0600,
    or on Windows an access list that also has SYSTEM and Administrators.
    Raises SecurityError if the secret is missing, too short, or readable by other users.
    """
    value = os.getenv(env_name)
    if value is not None:
        source, secret = env_name, value.encode("utf-8")
    else:
        if create and not path.exists():
            _create_secret(path)
        if not path.is_file():
            raise SecurityError(f"Secret not found: set {env_name} or create {path}.")
        return read_secret_file(path)
    return _checked_secret(secret, source)


def read_secret_file(path: Path) -> bytes:
    """Read a secret from a private file. Raises SecurityError if it is missing, too short, or readable by others."""
    if not path.is_file():
        raise SecurityError(f"Secret file not found: {path}.")
    _require_private(path)
    return _checked_secret(path.read_bytes().strip(), str(path))


def _checked_secret(secret: bytes, source: str) -> bytes:
    if len(secret) < MIN_SECRET_LENGTH:
        raise SecurityError(f"Secret in {source} is shorter than {MIN_SECRET_LENGTH} characters.")
    return secret


class AuthManager:
    """PBKDF2-HMAC-SHA256 credential store and HMAC-SHA256 session token issuer."""

    def __init__(self, secret_key: bytes | None = None) -> None:
        self._secret_key = secret_key or secrets.token_bytes(32)
        self._users: dict[str, tuple[bytes, bytes, Role]] = {}

    def register_user(self, username: str, password: str, role: Role) -> None:
        """Register a user with a salted PBKDF2-HMAC-SHA256 password hash."""
        if not username or not password:
            raise ValueError("Username and password must be non-empty.")
        salt = os.urandom(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        self._users[username] = (salt, digest, role)

    def authenticate(self, username: str, password: str, ttl_minutes: int = 60) -> SessionToken:
        """Verify credentials and issue a signed SessionToken."""
        record = self._users.get(username)
        if not record:
            raise SecurityError("Invalid username or password.")
        salt, expected_digest, role = record
        actual_digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise SecurityError("Invalid username or password.")

        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat()
        payload = f"{username}|{role.value}|{expires_at}".encode("utf-8")
        sig = hmac.new(self._secret_key, payload, hashlib.sha256).hexdigest()
        return SessionToken(username=username, role=role, expires_at=expires_at, signature=sig)

    def verify_token(self, token: SessionToken, required_roles: Iterable[Role] | None = None) -> bool:
        """Validate token signature, expiration, and optional role membership."""
        payload = f"{token.username}|{token.role.value}|{token.expires_at}".encode("utf-8")
        expected_sig = hmac.new(self._secret_key, payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(token.signature, expected_sig):
            raise SecurityError("Invalid session token signature.")
        if datetime.fromisoformat(token.expires_at) < datetime.now(timezone.utc):
            raise SecurityError("Session token expired.")
        if required_roles is not None and token.role not in set(required_roles):
            raise AccessDenied(f"Role {token.role.value} is not authorized for this action.")
        return True


class AllowlistedCommandRunner:
    """Executes only binaries whose SHA-256 digest matches an explicit allowlist."""

    def __init__(self, allowed_sha256_hex: set[str]) -> None:
        self._allowed = {h.upper() for h in allowed_sha256_hex}

    @classmethod
    def from_json_file(cls, path: Path) -> "AllowlistedCommandRunner":
        """Load SHA-256 allowlist from a JSON file."""
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(set(data.get("allowed_sha256", [])))

    @staticmethod
    def file_sha256(executable: Path) -> str:
        """Compute uppercase SHA-256 hex digest of a target file."""
        h = hashlib.sha256()
        with executable.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest().upper()

    def run(self, executable: Path, args: list[str] | None = None, timeout_sec: int = 30) -> subprocess.CompletedProcess[str]:
        """Verify executable SHA-256 against the allowlist before executing."""
        if not executable.is_file():
            raise SecurityError(f"Executable not found: {executable}")
        digest = self.file_sha256(executable)
        if digest not in self._allowed:
            raise SecurityError(f"Executable '{executable}' (SHA-256 {digest}) is not in the allowlist.")
        return subprocess.run(
            [str(executable), *(args or [])],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )


class DBAuthManager:
    """SQLite-backed PBKDF2-HMAC-SHA256 user store and HMAC-SHA256 session token manager."""

    def __init__(self, db: DatabaseManager, secret_key: bytes | None = None) -> None:
        self._db = db
        self._secret_key = secret_key or secrets.token_bytes(32)

    def register_user(self, username: str, password: str, role: Role) -> None:
        """Create or update a user in SQLite with a salted PBKDF2-HMAC-SHA256 hash."""
        if not username or not password:
            raise ValueError("Username and password must be non-empty.")
        salt = os.urandom(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        now = datetime.now(timezone.utc).isoformat()
        with self._db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO users (username, password_salt, password_hash, role, active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (username, salt, digest, role.value, now),
            )

    def deactivate_user(self, username: str) -> None:
        """Block a user from logging in and invalidate the user's current tokens."""
        with self._db.transaction(immediate=True) as conn:
            if conn.execute("UPDATE users SET active = 0 WHERE username = ?", (username,)).rowcount != 1:
                raise ValueError(f"Unknown user: {username}")

    def enable_user(self, username: str) -> None:
        """Re-enable a previously disabled user."""
        with self._db.transaction(immediate=True) as conn:
            if conn.execute("UPDATE users SET active = 1 WHERE username = ?", (username,)).rowcount != 1:
                raise ValueError(f"Unknown user: {username}")

    def reset_password(self, username: str, password: str) -> None:
        """Set a new salted PBKDF2-HMAC-SHA256 password for an existing user and end the user's sessions."""
        if not password:
            raise ValueError("Password must be non-empty.")
        salt = os.urandom(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        with self._db.transaction(immediate=True) as conn:
            if conn.execute(
                "UPDATE users SET password_salt = ?, password_hash = ? WHERE username = ?",
                (salt, digest, username),
            ).rowcount != 1:
                raise ValueError(f"Unknown user: {username}")

    def has_users(self, other_than: str = "") -> bool:
        """Return whether any user exists, active or not, apart from the named one."""
        with self._db.transaction() as conn:
            row = conn.execute("SELECT 1 FROM users WHERE username <> ? LIMIT 1", (other_than,)).fetchone()
        return row is not None

    def has_admin(self) -> bool:
        """Return whether an admin exists, active or not."""
        with self._db.transaction() as conn:
            return conn.execute("SELECT 1 FROM users WHERE role = ? LIMIT 1", (Role.ADMIN.value,)).fetchone() is not None

    def user_exists(self, username: str) -> bool:
        """Return whether the username is taken, by an active or a disabled user."""
        with self._db.transaction() as conn:
            return conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone() is not None

    def list_users(self) -> list[dict[str, object]]:
        """Return all users without password hashes."""
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT username, role, active, created_at FROM users ORDER BY username"
            ).fetchall()
        return [
            {
                "username": row["username"],
                "role": row["role"],
                "active": bool(row["active"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def authenticate(self, username: str, password: str, ttl_minutes: int = SESSION_MINUTES) -> SessionToken:
        """Verify credentials against SQLite and issue a signed SessionToken.

        A display user always gets DISPLAY_SESSION_MINUTES, because nobody is there to log in again.
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT password_salt, password_hash, role, active FROM users WHERE username = ?",
                (username,),
            ).fetchone()
        # Hash in every case, so the response time does not show whether the user exists.
        salt = bytes(row["password_salt"]) if row else bytes(16)
        actual_digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        if not row or not row["active"] or not hmac.compare_digest(actual_digest, bytes(row["password_hash"])):
            raise SecurityError("Invalid username or password.")

        role = Role(row["role"])
        if role is Role.DISPLAY:
            ttl_minutes = DISPLAY_SESSION_MINUTES
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat()
        sig = self._sign(username, role, expires_at, bytes(row["password_hash"]))
        return SessionToken(username=username, role=role, expires_at=expires_at, signature=sig)

    def _sign(self, username: str, role: Role, expires_at: str, password_hash: bytes) -> str:
        """Sign a session. The stored password hash is part of it, so a password reset ends every session."""
        payload = f"{username}|{role.value}|{expires_at}|{password_hash.hex()}".encode("utf-8")
        return hmac.new(self._secret_key, payload, hashlib.sha256).hexdigest()

    def verify_token(self, token: SessionToken, required_roles: Iterable[Role] | None = None) -> bool:
        """Validate signature, expiration, current user state, and optional role membership.

        Reads the database, so it must not be called inside an open transaction.
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT role, active, password_hash FROM users WHERE username = ?", (token.username,)
            ).fetchone()
        password_hash = bytes(row["password_hash"]) if row else b""
        expected_sig = self._sign(token.username, token.role, token.expires_at, password_hash)
        if not hmac.compare_digest(token.signature, expected_sig):
            raise SecurityError("Invalid session token signature.")
        if datetime.fromisoformat(token.expires_at) < datetime.now(timezone.utc):
            raise SecurityError("Session token expired.")
        if not row or not row["active"] or row["role"] != token.role.value:
            raise SecurityError("Session is no longer valid. Log in again.")
        if required_roles is not None and token.role not in set(required_roles):
            raise AccessDenied(f"Role {token.role.value} is not authorized for this action.")
        return True

    def require_approver(self, operator: SessionToken, approval: SessionToken | None, action: str) -> str:
        """Return the username that approves an action: the operator if senior enough, else the approver."""
        approver = operator if operator.role in APPROVERS else approval
        if approver is None:
            raise AccessDenied(f"{action} needs supervisor approval.")
        self.verify_token(approver, required_roles=APPROVERS)
        return approver.username

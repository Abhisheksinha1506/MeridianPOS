"""Tests for migrations, threading, secrets, config validation, log retention, and backups."""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from meridian_pos.core import (
    AuditLogger,
    BackupError,
    BackupManager,
    DatabaseManager,
    DBAuthManager,
    Role,
    SecurityError,
    configure_file_logging,
    load_secret,
    load_store_config,
)
from meridian_pos.core import windows_acl
from meridian_pos.core.security import _create_secret
from meridian_pos.provisioning import OsCommands

ROOT = Path(__file__).resolve().parents[1]
LEGACY_SQL = ROOT / "tests" / "fixtures" / "database_v1.sql"
CONFIG_PATH = ROOT / "config" / "store_default.ini"


def create_legacy_database(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SQL.read_text(encoding="utf-8"))
    conn.close()


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def open_db(self, path: Path | str = ":memory:") -> DatabaseManager:
        db = DatabaseManager(path)
        self.addCleanup(db.close)
        return db


class TestDatabase(TempDirTestCase):
    def test_legacy_database_is_migrated_without_data_loss(self) -> None:
        path = self.tmp / "legacy.db"
        create_legacy_database(path)
        for _ in range(2):  # Opening twice must be harmless.
            db = DatabaseManager(path)
            with db.transaction() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.schema_version)
                self.assertEqual(conn.execute("SELECT total_paise FROM sales").fetchone()[0], 33460)
                self.assertEqual(conn.execute("SELECT gross_cents FROM fiscal_z_reports").fetchone()[0], 33460)
            db.close()

    def test_newer_database_is_refused(self) -> None:
        path = self.tmp / "new.db"
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA user_version = 9999")
        conn.close()
        with self.assertRaises(RuntimeError):
            DatabaseManager(path)

    def test_shared_connection_is_thread_safe(self) -> None:
        audit = AuditLogger(self.open_db())
        audit.record("t", "start", "x")
        errors: list[Exception] = []

        def work() -> None:
            for _ in range(200):
                try:
                    audit.query(limit=5)
                except Exception as exc:
                    errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])


class TestSecretsAndTokens(TempDirTestCase):
    @unittest.skipIf(sys.platform == "win32", "Windows has access lists instead of modes")
    def test_secret_file_is_created_private_and_reused(self) -> None:
        path = self.tmp / "keys" / "token.key"
        with mock.patch.dict(os.environ, clear=False) as env:
            env.pop("MERIDIAN_HMAC_SECRET", None)
            secret = load_secret("MERIDIAN_HMAC_SECRET", path, create=True)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(load_secret("MERIDIAN_HMAC_SECRET", path), secret)
            path.chmod(0o644)
            with self.assertRaises(SecurityError):
                load_secret("MERIDIAN_HMAC_SECRET", path)
            with self.assertRaises(SecurityError):
                load_secret("MERIDIAN_HMAC_SECRET", self.tmp / "missing.key")

    def test_environment_secret_must_be_long(self) -> None:
        with mock.patch.dict(os.environ, {"MERIDIAN_HMAC_SECRET": "short"}):
            with self.assertRaises(SecurityError):
                load_secret("MERIDIAN_HMAC_SECRET", self.tmp / "k")
        with mock.patch.dict(os.environ, {"MERIDIAN_HMAC_SECRET": "s" * 32}):
            self.assertEqual(load_secret("MERIDIAN_HMAC_SECRET", self.tmp / "k"), b"s" * 32)

    def test_token_follows_current_user_state(self) -> None:
        db = self.open_db()
        auth = DBAuthManager(db, secret_key=b"k" * 32)
        auth.register_user("amy", "synth-pass", Role.SUPERVISOR)
        token = auth.authenticate("amy", "synth-pass")
        self.assertTrue(DBAuthManager(db, secret_key=b"k" * 32).verify_token(token))
        auth.register_user("amy", "synth-pass", Role.CASHIER)
        with self.assertRaises(SecurityError):
            auth.verify_token(token)
        token = auth.authenticate("amy", "synth-pass")
        auth.deactivate_user("amy")
        with self.assertRaises(SecurityError):
            auth.verify_token(token)


def create_for_test(path: Path) -> int:
    """Stand in for windows_acl.create_private on any system."""
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)


@unittest.skipUnless(sys.platform == "win32", "needs real Windows access lists")
class TestSecretsOnWindows(TempDirTestCase):
    def test_file_is_private_from_the_start(self) -> None:
        """The folder lets ordinary users read new files, as C:\\ProgramData does."""
        subprocess.run(["icacls", str(self.tmp), "/grant", "*S-1-5-32-545:(OI)(CI)R"], check=True, capture_output=True)
        open_file, private = self.tmp / "open.txt", self.tmp / "private.key"
        open_file.touch()
        self.assertTrue(windows_acl.exposes_to_others(windows_acl.read_sddl(open_file)))
        fd = windows_acl.create_private(private)
        try:
            self.assertFalse(windows_acl.exposes_to_others(windows_acl.read_sddl(private)))
            os.write(fd, b"secret")
        finally:
            os.close(fd)
        self.assertEqual(private.read_bytes(), b"secret")
        with self.assertRaises(FileExistsError):
            windows_acl.create_private(private)

    def test_tools_come_only_from_the_system_folder(self) -> None:
        """Windows also searches the current folder, where anyone may have put a program."""
        self.enterContext(contextlib.chdir(self.tmp))
        for name in ("netsh.exe", "planted.exe"):
            Path(name).write_bytes(b"not a program")
        self.assertEqual(windows_acl.system_tool("netsh").parent.name.lower(), "system32")
        self.assertIn("interface", OsCommands(apply=True).run("netsh", "interface", "show", "interface").lower())
        with self.assertRaises(FileNotFoundError):
            windows_acl.system_tool("planted")
        self.assertFalse(OsCommands(apply=True).has("planted"))

    def test_secret_file_is_created_private_and_reused(self) -> None:
        path = self.tmp / "keys" / "token.key"
        secret = load_secret("MERIDIAN_UNSET_FOR_TEST", path, create=True)
        self.assertEqual(load_secret("MERIDIAN_UNSET_FOR_TEST", path), secret)
        subprocess.run(["icacls", str(path), "/grant", "*S-1-5-32-545:R"], check=True, capture_output=True)
        with self.assertRaisesRegex(SecurityError, "accessible to other users"):
            load_secret("MERIDIAN_UNSET_FOR_TEST", path)


class TestWindowsSecrets(TempDirTestCase):
    """Runs the Windows branch of load_secret on any system, with the Windows calls replaced."""

    PRIVATE = "O:BAD:PAI(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;OW)"
    SERVICE = "S-1-5-21-1-2-3-1005"
    EXPOSED = "O:BAD:AI(A;ID;FA;;;SY)(A;ID;FA;;;BA)(A;ID;0x1200a9;;;BU)"

    def setUp(self) -> None:
        super().setUp()
        self.path = self.tmp / "keys" / "token.key"
        self.sddl = mock.Mock(return_value=self.PRIVATE)
        self.create = mock.Mock(side_effect=create_for_test)
        for patch in (
            mock.patch("meridian_pos.core.security.IS_WINDOWS", True),
            mock.patch.object(windows_acl, "read_sddl", self.sddl),
            mock.patch.object(windows_acl, "create_private", self.create),
            mock.patch.object(windows_acl, "service_account_sid", return_value=self.SERVICE),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def load(self, create: bool = False) -> bytes:
        return load_secret("MERIDIAN_UNSET_FOR_TEST", self.path, create=create)

    def test_secret_is_written_through_the_file_that_was_created_private(self) -> None:
        secret = self.load(create=True)
        self.create.assert_called_once_with(self.path)
        self.path.chmod(0o666)  # Windows always reports this mode.
        self.assertEqual(self.load(), secret)

    def test_exposed_or_unreadable_permissions_are_refused(self) -> None:
        self.load(create=True)
        self.sddl.return_value = self.EXPOSED
        with self.assertRaisesRegex(SecurityError, "accessible to other users"):
            self.load()
        self.sddl.side_effect = OSError("access denied")
        with self.assertRaisesRegex(SecurityError, "could not be checked"):
            self.load()

    def test_failure_leaves_no_file_and_keeps_an_existing_one(self) -> None:
        self.create.side_effect = PermissionError("denied")
        with self.assertRaises(PermissionError):
            self.load(create=True)
        self.assertFalse(self.path.exists())
        self.create.side_effect = create_for_test
        with mock.patch("meridian_pos.core.security.secrets.token_hex", side_effect=OSError("disk full")):
            with self.assertRaises(SecurityError):
                self.load(create=True)
        self.assertFalse(self.path.exists())
        self.path.write_text("made by another process", encoding="ascii")
        with self.assertRaises(FileExistsError):
            _create_secret(self.path)
        self.assertEqual(self.path.read_text(encoding="ascii"), "made by another process")

    def test_service_account_may_read_a_key_but_no_other_user(self) -> None:
        self.load(create=True)
        self.sddl.return_value = f"{self.PRIVATE}(A;ID;FR;;;{self.SERVICE})"
        self.load()
        self.sddl.return_value = f"{self.PRIVATE}(A;ID;FR;;;S-1-5-21-1-2-3-1006)"
        with self.assertRaisesRegex(SecurityError, "accessible to other users"):
            self.load()

    def test_new_key_is_open_to_the_service_account_only_if_it_exists(self) -> None:
        with mock.patch.object(windows_acl, "service_account_sid", return_value=None):
            alone = windows_acl.private_sddl()
        self.assertFalse(windows_acl.exposes_to_others(f"O:BA{alone}"))
        shared = windows_acl.private_sddl()
        self.assertEqual(shared, f"{alone}(A;;FR;;;{self.SERVICE})")
        self.assertFalse(windows_acl.exposes_to_others(f"O:BA{shared}", self.SERVICE))

    def test_administrators_only(self) -> None:
        """Stricter than a key: neither the service account nor an ordinary owner is accepted."""
        private = "D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        for sddl, closed in (
            (f"O:BA{private}", True),
            (f"O:SY{private}", True),
            (f"O:{self.SERVICE}{private}", False),
            (f"O:BA{private}(A;OICI;FR;;;{self.SERVICE})", False),
            (self.EXPOSED, False),
            ("", False),
        ):
            with self.subTest(sddl=sddl):
                self.assertEqual(windows_acl.is_administrators_only(sddl), closed)

    def test_access_list_check(self) -> None:
        user = "S-1-5-21-1-2-3-1001"
        for sddl, exposed in (
            (self.PRIVATE, False),
            ("O:BAG:SYD:AI(A;ID;FA;;;SY)(A;ID;FA;;;BA)", False),
            (f"O:{user}D:P(A;;FA;;;{user})(A;;FA;;;SY)", False),
            ("O:BAD:P(D;;FA;;;WD)(A;;FA;;;BA)", False),
            (self.EXPOSED, True),
            ("O:BAD:(A;;FR;;;WD)", True),
            (f"O:BAD:P(A;;FA;;;BA)(A;;FR;;;{user})", True),
            ("O:BAD:NO_ACCESS_CONTROL", True),
            ("O:BA", True),
            ("", True),
            ('O:BAD:(XA;;FR;;;BA;(@User.x == "(1)"))', True),
        ):
            with self.subTest(sddl=sddl):
                self.assertEqual(windows_acl.exposes_to_others(sddl), exposed)


class TestConfigValidation(TempDirTestCase):
    def load_with(self, old: str, new: str):
        text = CONFIG_PATH.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path = self.tmp / "store.ini"
        path.write_text(text.replace(old, new), encoding="utf-8")
        return load_store_config(path)

    def test_invalid_values_fail_fast(self) -> None:
        for old, new in (
            ("idc_target_port = 8888", "idc_target_port = 70000"),
            ("idc_target_port = 8888", "idc_target_port = abc"),
            ("ip_address = 127.0.0.1", "ip_address = 300.1.1.1"),
            ("timezone = Asia/Kolkata", "timezone = Mars/Base"),
            ("default_opening_float_paise = 0", "default_opening_float_paise = 10.5"),
            ("log_history_days = 180", "log_history_days = 0"),
        ):
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.load_with(old, new)

    def test_byte_order_mark_is_accepted(self) -> None:
        """Notepad and PowerShell 5.1 can put a byte-order mark at the start of the file."""
        path = self.tmp / "store.ini"
        path.write_bytes(b"\xef\xbb\xbf" + CONFIG_PATH.read_bytes())
        self.assertEqual(load_store_config(path), load_store_config(CONFIG_PATH))

    def test_data_path_that_is_a_file_is_refused(self) -> None:
        blocker = self.tmp / "file"
        blocker.write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.load_with("backup_dir = data/backups", f"backup_dir = {blocker}")


class TestLogs(TempDirTestCase):
    def test_file_logs_rotate(self) -> None:
        audit = AuditLogger(self.open_db(), logger_name="meridian_test_rotation")
        logger = logging.getLogger("meridian_test_rotation")
        logger.propagate = False
        handler = configure_file_logging(self.tmp / "logs", "meridian_test_rotation", max_bytes=500, backup_count=2)
        self.assertIs(configure_file_logging(self.tmp / "logs", "meridian_test_rotation"), handler)
        for number in range(40):
            audit.record("t", "event", f"number={number}")
        handler.close()
        logger.removeHandler(handler)
        files = list((self.tmp / "logs").iterdir())
        self.assertEqual(len(files), 3)
        self.assertIn("number=39", (self.tmp / "logs" / "meridian_pos.log").read_text(encoding="utf-8"))

    def test_prune_removes_only_old_audit_rows(self) -> None:
        db = self.open_db()
        audit = AuditLogger(db)
        audit.record("t", "old", "x")
        old = (datetime.now(timezone.utc) - timedelta(days=181)).isoformat()
        with db.transaction() as conn:
            conn.execute("UPDATE audit_logs SET created_at = ?", (old,))
        audit.record("t", "new", "x")
        self.assertEqual(audit.prune(180), 1)
        self.assertEqual([r["action"] for r in audit.query()], ["audit_pruned", "new"])
        with self.assertRaises(ValueError):
            audit.prune(0)


class TestBackup(TempDirTestCase):
    def test_backup_corrupt_restore_recovers_everything(self) -> None:
        path = self.tmp / "pos.db"
        create_legacy_database(path)
        db = DatabaseManager(path)
        backups = BackupManager(db, AuditLogger(db), self.tmp / "backups", keep=2)
        tables = ("users", "shifts", "sales", "invoice_sequences", "fiscal_z_reports")

        def snapshot(manager: DatabaseManager) -> dict:
            with manager.transaction() as conn:
                return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}

        before = snapshot(db)
        created = [backups.create() for _ in range(3)]
        self.assertFalse(created[0].exists())
        if os.name == "posix":  # On Windows the installer closes the data folder.
            self.assertEqual(created[2].stat().st_mode & 0o777, 0o600)
        with self.assertRaises(BackupError):
            BackupManager.restore(created[2], path)  # Database is still open.
        db.close()

        path.write_bytes(b"damaged" * 1000)
        safety_copy = BackupManager.restore(created[2], path)
        self.assertEqual(safety_copy.read_bytes()[:7], b"damaged")
        self.assertEqual(snapshot(self.open_db(path)), before)

    def test_damaged_backup_is_refused_and_target_kept(self) -> None:
        path = self.tmp / "pos.db"
        create_legacy_database(path)
        content = path.read_bytes()
        bad = self.tmp / "bad.db"
        bad.write_bytes(b"not a database" * 100)
        with self.assertRaises(BackupError):
            BackupManager.restore(bad, path)
        with self.assertRaises(BackupError):
            BackupManager.restore(self.tmp / "missing.db", path)
        self.assertEqual(path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()

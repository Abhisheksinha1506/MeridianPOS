"""Tests for MeridianPOS core infrastructure: config, database, audit logging, and security."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from meridian_pos.core import (
    AllowlistedCommandRunner,
    AuditLogger,
    AuthManager,
    DatabaseManager,
    Role,
    SecurityError,
    collect_diagnostics,
    load_store_config,
    resolve_backoffice_ip,
)


class TestCoreInfrastructure(unittest.TestCase):
    def test_resolve_backoffice_ip(self) -> None:
        self.assertEqual(resolve_backoffice_ip("192.0.2.11", 10), "192.0.2.10")
        with self.assertRaises(ValueError):
            resolve_backoffice_ip("192.0.2.11", 0)

    def test_load_store_config(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
        cfg = load_store_config(cfg_path)
        self.assertEqual(cfg.terminal_id, "IN00101-POS01")
        self.assertEqual(cfg.backoffice_ip, "127.0.0.10")

    def test_auth_manager_and_rbac(self) -> None:
        auth = AuthManager(secret_key=b"test-secret-key")
        auth.register_user("alice", "s3cr3t-pass", Role.SUPERVISOR)
        token = auth.authenticate("alice", "s3cr3t-pass")
        self.assertTrue(auth.verify_token(token, required_roles=[Role.SUPERVISOR, Role.ADMIN]))

        with self.assertRaises(SecurityError):
            auth.verify_token(token, required_roles=[Role.ADMIN])
        with self.assertRaises(SecurityError):
            auth.authenticate("alice", "wrong-pass")

    def test_allowlisted_command_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            windows = sys.platform == "win32"
            script = Path(tmp) / ("hello.bat" if windows else "hello.sh")
            script.write_text("@echo ok\n" if windows else "#!/bin/sh\necho ok\n", encoding="utf-8")
            script.chmod(0o755)

            digest = AllowlistedCommandRunner.file_sha256(script)
            runner = AllowlistedCommandRunner({digest})
            res = runner.run(script)
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "ok")

            blocked_runner = AllowlistedCommandRunner({"0" * 64})
            with self.assertRaises(SecurityError):
                blocked_runner.run(script)

    def test_audit_logger_and_diagnostics(self) -> None:
        db = DatabaseManager(":memory:")
        try:
            audit = AuditLogger(db)
            audit.record("tester", "boot", "system initialized", level="INFO")
            audit.record("tester", "disk", "low space", level="WARNING")
            warnings = audit.query(level="WARNING")
            self.assertEqual(len(warnings), 1)
            self.assertEqual(warnings[0]["action"], "disk")

            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "sysinfo.txt"
                src.write_text("CPU=OK", encoding="utf-8")
                out_dir = Path(tmp) / "upload"
                copied = collect_diagnostics([src, Path(tmp) / "missing.log"], out_dir)
                self.assertEqual(len(copied), 1)
                self.assertTrue((out_dir / "diagnostics_manifest.json").is_file())
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()

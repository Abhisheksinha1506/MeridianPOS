"""Tests for the recovery drill and the deployment files."""

from __future__ import annotations

import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

from meridian_pos.core import client_tls_context, load_secret, load_store_config, server_tls_context

from .support import ROOT

DEPLOY = ROOT / "deploy"


class TestDeployment(unittest.TestCase):
    def test_disaster_recovery_drill(self) -> None:
        result = subprocess.run(
            [sys.executable, str(DEPLOY / "dr_drill.py")], capture_output=True, text=True, timeout=120, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("drill passed", result.stdout)

    def test_install_script_is_valid_and_lists_every_unit(self) -> None:
        script = DEPLOY / "install_linux.sh"
        self.assertEqual(subprocess.run(["sh", "-n", str(script)], check=False).returncode, 0)
        units = re.search(r'^UNITS="(.+)"$', script.read_text(encoding="utf-8"), re.MULTILINE).group(1).split()
        self.assertEqual(sorted(units), sorted(p.name for p in DEPLOY.glob("meridian-*")))

    def assert_in_order(self, text: str, *parts: str) -> None:
        positions = []
        for part in parts:
            self.assertIn(part, text)
            positions.append(text.index(part))
        self.assertEqual(positions, sorted(positions), parts)

    def test_windows_installer_checks_timezone_data_before_switching(self) -> None:
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assert_in_order(
            script, '"--require-hashes"', "@PipArgs", "ZoneInfo('Asia/Kolkata')", "Remove-Item -Recurse -Force $CurrentDir"
        )
        self.assertIn('"--only-binary=:all:"', script)
        self.assertIn("Copy-Item -Recurse -Force $Release $TempApp", script)
        requirements = (DEPLOY / "requirements-windows.txt").read_text(encoding="utf-8")
        self.assertRegex(requirements, r"(?m)^tzdata==[0-9.]+ --hash=sha256:[0-9a-f]{64}$")
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertTrue(project["dependencies"])
        for dependency in project["dependencies"]:  # Linux terminals install nothing from outside.
            self.assertTrue(dependency.endswith("; sys_platform == 'win32'"), dependency)

    def test_windows_installer_runs_only_an_all_users_python(self) -> None:
        """The tasks run as SYSTEM, so a Python that a user can change would give that user the machine."""
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assert_in_order(script, "HKLM:\\SOFTWARE\\Python\\PythonCore", "StartsWith($ProgramFilesPrefix", "& $PythonExe")
        self.assertNotIn("Get-Command py", script)
        for line in script.splitlines():
            if line.startswith("& $PythonExe") or "= & $PythonExe" in line:
                with self.subTest(line=line):  # Isolated: no code from the current or the user's folder.
                    self.assertRegex(line, r"& \$PythonExe (-I|@PipArgs)")
        self.assertIn('"-I", "-m", "pip"', script)

    def test_windows_installer_protects_folders_before_writing_keys(self) -> None:
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assert_in_order(
            script,
            "Protect-Folder $BaseDataDir\n",
            "Get-ChildItem -LiteralPath $BaseDataDir -Recurse -Force",
            'Protect-Folder $ConfigDir "ReadAndExecute"\n',
            'Protect-Folder $DataDir "Modify"\n',
            "WriteAllText($StoreIni",
            "secrets.token_hex",
        )
        self.assertIn("$Acl.SetOwner($AdminsSid)", script)
        self.assertIn("$Acl.SetAccessRuleProtection($true, $false)", script)
        self.assertIn("UTF8Encoding($false)", script)
        self.assertNotIn("Set-Content -Path $StoreIni", script)

    def test_windows_server_and_backup_run_without_admin_rights(self) -> None:
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        tasks = {line.split('"')[1]: line for line in script.splitlines() if line.startswith("Register-ScheduledTask")}
        self.assertEqual(set(tasks), {"MeridianWayStation", "MeridianBackup", "MeridianProvisionResume"})
        for name in ("MeridianWayStation", "MeridianBackup"):
            with self.subTest(task=name):
                self.assertIn("@AsServiceAccount", tasks[name])
                self.assertNotIn("$SystemPrincipal", tasks[name])
        self.assertIn('$AsServiceAccount = @{ User = $AccountLogon; Password = $Password; RunLevel = "Limited" }', script)
        self.assertIn("-ExecutionTimeLimit ([TimeSpan]::Zero)", script)  # The default ends the server after 72 hours.
        self.assertIn("-Settings $ServerSettings", tasks["MeridianWayStation"])
        self.assertIn('waystation --env-file "$WayStationEnv"', script)
        self.assertNotIn("Write-Host $Password", script)

    def test_windows_installer_stops_the_old_server_and_finishes_with_the_marker(self) -> None:
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assert_in_order(
            script,
            "\nAssert-AccountUsable\n",
            "The timezone data in $Release does not work.",  # A failed download must leave the old server running.
            "\nStop-MeridianProcesses\n",
            "Protect-Folder $BaseDataDir\n",
            'Protect-Folder $DataDir "Modify"\n',
            "/reset /T",
            "Rename-Item -Path $TempApp",
            "Register-ScheduledTask",
            "WriteAllText($MigratedMarker",
            "Start-ScheduledTask",
        )

    def test_windows_marker_counts_only_for_a_protected_data_folder(self) -> None:
        """An administrator may have deleted the data folder. The new one needs its permissions again."""
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assertIn("$Migrated = $Checked -and (Test-Path -LiteralPath $MigratedMarker)", script)

    def test_windows_installer_ends_every_process_of_the_service_account(self) -> None:
        """A program left by a taken-over server could swap folders while the installer sets permissions."""
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assertIn("Get-Process -IncludeUserName | Where-Object { $_.UserName -eq $AccountLogon }", script)

    def test_windows_provisioning_keeps_its_own_state(self) -> None:
        """SYSTEM runs it, so it must not open files that the server's account can change."""
        script = (DEPLOY / "install_windows.ps1").read_text(encoding="utf-8")
        self.assertIn("Protect-Folder $ProvisioningDir\n", script)
        self.assertIn('if "%%~A"=="--apply-os" set "DB=$ProvisioningDir\\state.db"', script)

    def test_windows_key_script_checks_every_openssl_call(self) -> None:
        """A failed call must not end with "Store keys created"."""
        lines = (ROOT / "deploy" / "make_store_keys.ps1").read_text(encoding="utf-8").splitlines()
        calls = [number for number, line in enumerate(lines) if line.strip().startswith("& openssl ")]
        self.assertEqual(len(calls), 5)
        for number in calls:
            self.assertIn("if ($LASTEXITCODE -ne 0) { throw ", lines[number + 1])

    def test_both_key_scripts_give_certificates_the_same_extensions(self) -> None:
        """Python 3.13 and newer refuse a CA without key usage, and a certificate without its key identifiers."""
        for name in ("make_store_keys.sh", "make_store_keys.ps1"):
            text = (DEPLOY / name).read_text(encoding="utf-8")
            for extension in (
                "basicConstraints = critical,CA:TRUE,pathlen:0",
                "keyUsage = critical,keyCertSign,cRLSign",
                "basicConstraints = critical,CA:FALSE",
                "keyUsage = critical,digitalSignature,keyEncipherment",
                "extendedKeyUsage = serverAuth",
                "subjectKeyIdentifier = hash",
                "authorityKeyIdentifier = keyid",
            ):
                with self.subTest(script=name, extension=extension):
                    self.assertIn(extension + "\n", text)

    def test_windows_key_folder_is_private_before_the_first_key(self) -> None:
        script = (DEPLOY / "make_store_keys.ps1").read_text(encoding="utf-8")
        self.assert_in_order(
            script,
            "$Acl.SetAccessRuleProtection($true, $false)",
            "if (Test-Path -LiteralPath $OutDir) {",
            "Assert-Private $OutDir",
            "Protect-Folder $OutDir",
            "New-Item -ItemType Directory -Force -Path $CaDir",
            "openssl genrsa",
            "idc.key",
        )

    def test_service_user_cannot_supply_program_code(self) -> None:
        """The data folder belongs to the service user, so Python must not import from it, above all as root."""
        for path in [*DEPLOY.glob("*.service"), DEPLOY / "install_linux.sh"]:
            for line in path.read_text(encoding="utf-8").splitlines():
                if "PYTHONPATH=" in line:
                    with self.subTest(path=path.name):
                        self.assertIn("PYTHONSAFEPATH=1", line)
        resume = (DEPLOY / "meridian-provision-resume.service").read_text(encoding="utf-8")
        installer = (DEPLOY / "install_linux.sh").read_text(encoding="utf-8")
        # Root keeps its provisioning state in its own folder and never opens the service user's folder.
        state = "/var/lib/meridian-pos-provisioning"
        self.assertNotIn("/var/lib/meridian-pos/", resume)
        self.assertIn(f"ConditionPathExists={state}/provisioning/reboot.flag\n", resume)
        self.assertIn(f"--db {state}/state.db provision-resume --apply-os\n", resume)
        self.assertIn(f"STATE_DIR={state}\n", installer)
        self.assertIn('install -d -m 0755 -o root -g root "$STATE_DIR"\n', installer)
        self.assertIn(f"database={state}/state.db\n", installer)
        for text in (resume, installer):
            self.assertNotRegex(text, r"chown -R meridian")
        self.assertNotIn("User=", resume)
        self.assertIn("WorkingDirectory=/\n", resume)
        self.assertIn("After=network-online.target NetworkManager.service", resume)

    def test_no_open_bind_without_tls(self) -> None:
        for path in DEPLOY.iterdir():
            if path.is_dir():
                continue
            for line in path.read_text(encoding="utf-8").splitlines():
                if "0.0.0.0" in line:
                    with self.subTest(path=path.name):
                        self.assertIn("--tls-cert", line)

    def test_production_template_loads_and_holds_no_secret(self) -> None:
        path = ROOT / "config" / "store_prod.example.ini"
        config = load_store_config(path)
        self.assertTrue(config.idc_tls)
        for name in ("log_dir", "backup_dir", "update_staging_dir", "idc_ca_file", "idc_key_file", "manifest_key_file"):
            with self.subTest(name=name):
                self.assertTrue(getattr(config, name).startswith(("/etc/meridian-pos/", "/var/lib/meridian-pos/")))
        text = path.read_text(encoding="utf-8")
        self.assertIn("CHANGE", text)
        self.assertNotRegex(text, r"[0-9a-fA-F]{32}|BEGIN")

    def test_android_installer_script_and_syntax(self) -> None:
        script = DEPLOY / "install_android.sh"
        self.assertTrue(script.is_file())
        if sys.platform != "win32":
            result = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        text = script.read_text(encoding="utf-8")
        self.assertIn("ANDROID_ROOT", text)
        self.assertIn("meridian-waystation", text)


@unittest.skipIf(sys.platform == "win32", "make_store_keys.sh is for Linux and macOS")
@unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
class TestStoreKeys(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "store"

    def make(self, *terminals: str, out: Path | None = None) -> subprocess.CompletedProcess[str]:
        script = str(DEPLOY / "make_store_keys.sh")
        return subprocess.run(
            ["sh", script, "--out", str(out or self.out), *terminals], capture_output=True, text=True, timeout=60, check=False
        )

    def files(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.out)): p.read_bytes() for p in sorted(self.out.rglob("*")) if p.is_file()}

    def test_each_terminal_gets_only_what_it_needs(self) -> None:
        result = self.make("POS01=127.0.0.1", "POS02=192.0.2.12,till2.store.example", "KVS01=192.0.2.21", "ORB01=192.0.2.31")
        self.assertEqual(result.returncode, 0, result.stderr)
        files = self.files()
        pos = {"ca.crt", "idc.key", "server.crt", "server.key"}
        expected = {f"{name}/{file}" for name in ("POS01", "POS02") for file in pos}
        expected |= {"KVS01/ca.crt", "ORB01/ca.crt", "ca-offline/ca.crt", "ca-offline/ca.key"}
        self.assertEqual(set(files), expected)
        for name in files:
            if name.endswith(".key"):
                self.assertEqual((self.out / name).stat().st_mode & 0o777, 0o600, name)
        self.assertNotEqual(files["POS01/idc.key"], files["POS02/idc.key"])
        for secret in ("POS01/idc.key", "POS02/idc.key"):
            self.assertNotIn(files[secret].strip().decode(), result.stdout + result.stderr)
        self.assertGreaterEqual(len(load_secret("MERIDIAN_UNSET_FOR_TEST", self.out / "POS01" / "idc.key")), 32)
        self.handshake()

        # A terminal can be added later with the same CA. Nothing that exists changes.
        self.assertEqual(self.make("POS03=192.0.2.13").returncode, 0)
        after = self.files()
        self.assertEqual({k: after[k] for k in files}, files)
        self.assertEqual(after["POS03/ca.crt"], files["POS01/ca.crt"])
        self.assertNotEqual(self.make("POS04=192.0.2.14", "POS01=127.0.0.1").returncode, 0)
        self.assertEqual(self.files(), after)

    def handshake(self) -> None:
        """The certificate must pass the strict checks of the project's own client."""
        folder = self.out / "POS01"
        server = server_tls_context(folder / "server.crt", folder / "server.key")
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def serve() -> None:
            raw, _ = listener.accept()
            with server.wrap_socket(raw, server_side=True) as secure:
                secure.sendall(b"ok")

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        client = client_tls_context(self.out / "KVS01" / "ca.crt")
        with socket.create_connection(listener.getsockname(), timeout=10) as raw:
            with client.wrap_socket(raw, server_hostname="127.0.0.1") as secure:
                self.assertEqual(secure.recv(2), b"ok")
        thread.join(timeout=10)

    def test_bad_arguments_create_nothing(self) -> None:
        for terminals in ((), ("POS1=192.0.2.1",), ("POS01=999.0.2.1",), ("POS01=192.0.2.1", "POS01=192.0.2.2"),
                          ("XXX01=192.0.2.1",), ("POS01=192.0.2.1,bad name",), ("POS01=192.0.2.1", "../x=192.0.2.2")):  # fmt: skip
            with self.subTest(terminals=terminals):
                self.assertNotEqual(self.make(*terminals).returncode, 0)
                self.assertFalse(self.out.exists())

    def test_keys_are_never_written_into_the_project(self) -> None:
        for out in (ROOT / "store-keys-test", ROOT / "config" / ".." / "store-keys-test"):
            result = self.make("POS01=192.0.2.11", out=out)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("project", result.stderr)
            self.assertFalse((ROOT / "store-keys-test").exists())


if __name__ == "__main__":
    unittest.main()

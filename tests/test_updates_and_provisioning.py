"""Tests for signed updates, the poller, OS plugins behind dry-run guards, and resume after reboot."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from meridian_pos.cli import main
from meridian_pos.core import AuditLogger, DatabaseManager, SecurityError
from meridian_pos.provisioning import DeviceProfile, OsCommands, ProvisioningEngine, ProvisioningPlugin
from meridian_pos.provisioning.os_commands import require_administrators_folder, require_root_folder
from meridian_pos.updates import UpdateManager, UpdatePackage, UpdatePoller, UpdateStatus, sign_updates

from .support import ROOT, SaleTestCase, close_log_files

KEY = b"synthetic-update-key-0123456789abc"
PROFILES = ROOT / "config" / "profiles"


class TestSignedUpdates(SaleTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "source"
        self.staging = Path(tmp.name) / "staging"
        self.source.mkdir()
        self.manager = UpdateManager(self.db, self.pos.audit, self.config, self.staging, KEY)

    def publish(self, version: int, content: bytes = b"one", key: bytes = KEY, **fields) -> None:
        (self.source / "till.pkg").write_bytes(content)
        package = {"package_id": "TILL", "version": f"1.0.{version}", "filename": "till.pkg", **fields}
        (self.source / "packages.json").write_text(json.dumps([package]), encoding="utf-8")
        sign_updates(self.source, version, key)

    def ledger(self) -> list[tuple]:
        return self.rows("SELECT package_id, version, status FROM update_ledger ORDER BY package_id")

    def test_signed_update_is_staged_once(self) -> None:
        self.publish(1)
        self.assertEqual(self.manager.check(self.source), {"TILL": UpdateStatus.INSTALLED})
        staged = self.staging / "TILL" / "till.pkg"
        self.assertEqual(staged.read_bytes(), b"one")
        before = staged.stat().st_mtime_ns
        self.manager.check(self.source)
        self.assertEqual(staged.stat().st_mtime_ns, before)
        self.publish(2, b"two")
        self.manager.check(self.source)
        self.assertEqual(staged.read_bytes(), b"two")
        self.assertEqual([p.name for p in self.staging.iterdir()], ["TILL"])

    def test_tampering_is_refused_and_logged(self) -> None:
        manifest = self.source / "manifest.json"
        self.publish(5)
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document["payload"]["packages"][0]["sha256"] = "0" * 64
        for text in (json.dumps(document), "{", "[]"):
            manifest.write_text(text, encoding="utf-8")
            with self.subTest(text=text[:5]), self.assertRaises(SecurityError):
                self.manager.check(self.source)
            self.assertEqual(self.ledger(), [("MANIFEST", "", "bad_checksum")])
        self.publish(5, key=b"another-synthetic-key-0123456789ab")
        with self.assertRaises(SecurityError):
            self.manager.check(self.source)
        self.publish(5)
        (self.source / "till.pkg").write_bytes(b"changed")
        self.assertEqual(self.manager.check(self.source), {"TILL": UpdateStatus.BAD_CHECKSUM})
        self.assertFalse((self.staging / "TILL").exists())
        self.publish(5)
        self.manager.check(self.source)
        self.publish(4)
        with self.assertRaises(SecurityError):  # Replay of an older manifest.
            self.manager.check(self.source)

    def test_names_cannot_leave_the_staging_folder(self) -> None:
        for name in ("../evil", "/tmp/evil", "..", ".", "", "a/b", "a\\b", "TILL.bak", "-x"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    UpdatePackage(package_id=name, version="1", filename="till.pkg", sha256="0" * 64)
                with self.assertRaises(ValueError):
                    UpdatePackage(package_id="TILL", version="1", filename=name, sha256="0" * 64)

    def test_failed_update_keeps_the_working_copy(self) -> None:
        self.publish(1)
        self.manager.check(self.source)
        self.publish(2, b"two")
        for target in ("shutil.copyfile", "os.replace"):
            real = {"shutil.copyfile": None, "os.replace": os.replace}[target]
            calls = []

            def fail_on_second(*args, **kwargs):
                calls.append(args)
                if real is None or len(calls) == 2:
                    raise OSError("disk full")
                return real(*args, **kwargs)

            with self.subTest(target=target), mock.patch(f"meridian_pos.updates.manager.{target}", side_effect=fail_on_second):
                self.assertEqual(self.manager.check(self.source), {"TILL": UpdateStatus.FAILED})
            self.assertEqual((self.staging / "TILL" / "till.pkg").read_bytes(), b"one")
        self.assertEqual(self.manager.check(self.source), {"TILL": UpdateStatus.INSTALLED})

    def test_crash_between_renames_is_repaired(self) -> None:
        self.publish(1)
        self.manager.check(self.source)
        (self.staging / "TILL").rename(self.staging / "TILL.bak")
        self.manager.export_xml_ledger()
        self.assertTrue((self.staging / "TILL.bak").exists())  # Reading the history changes no files.
        self.manager.check(self.source)
        self.assertEqual((self.staging / "TILL" / "till.pkg").read_bytes(), b"one")
        self.assertFalse((self.staging / "TILL.bak").exists())

    def test_reboot_update_waits_for_the_shift(self) -> None:
        self.publish(1, requires_reboot=True)
        self.assertEqual(self.manager.check(self.source), {"TILL": UpdateStatus.DEFERRED})
        self.assertFalse((self.staging / "TILL").exists())
        self.assertIn("<deferred><package", self.manager.export_xml_ledger())
        self.pos.shifts.close_shift(self.cashier)
        self.assertEqual(self.manager.check(self.source), {"TILL": UpdateStatus.INSTALLED})

    def test_poller_jitter_and_survival(self) -> None:
        delays = [UpdatePoller(self.manager, self.source, 1200, 600).next_delay() for _ in range(200)]
        self.assertTrue(all(1200 <= d <= 1800 for d in delays))
        self.assertGreater(len(set(delays)), 100)
        poller = UpdatePoller(self.manager, self.source, 0.02, 0)
        poller.start()
        self.addCleanup(poller.stop)
        time.sleep(0.1)  # No manifest yet: polls fail, the thread goes on.
        self.publish(1)
        deadline = time.monotonic() + 5
        while not (self.staging / "TILL").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((self.staging / "TILL").exists())


class FakeRunner:
    """Records commands and answers from a table keyed by the first words of the command."""

    def __init__(self, failures: tuple[str, ...] = (), output: dict[str, str] | None = None) -> None:
        self.commands: list[list[str]] = []
        self.failures = failures
        self.output = output or {}

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(argv)
        line = " ".join(argv)
        failed = any(line.startswith(prefix) for prefix in self.failures)
        text = next((out for prefix, out in self.output.items() if line.startswith(prefix)), "")
        return subprocess.CompletedProcess(argv, int(failed), text, "failed" if failed else "")


class RebootNow(BaseException):
    """Stands for power loss: no handler in the engine may catch it."""


class ProvisioningTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "work"
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)
        self.profile = DeviceProfile.from_json_file(PROFILES / "sample_kvs.json")
        self.runner = FakeRunner(output={"realm list": "domain-name: store.example\nconfigured: kerberos-member\n"})

    def engine(self, real: bool = True, tools=("nmcli", "xrandr"), runner=None) -> ProvisioningEngine:
        os_commands = OsCommands(
            apply=real,
            runner=runner or self.runner,
            find_tool=lambda name: f"/usr/bin/{name}" if name in tools else None,
            netplan_dir=self.work / "netplan",
            platform="linux",
        )
        return ProvisioningEngine(self.db, AuditLogger(self.db), self.work, os_commands)

    def lines(self) -> list[str]:
        return [" ".join(command) for command in self.runner.commands]


class TestOsPlugins(ProvisioningTestCase):
    def test_dry_run_runs_nothing_and_claims_nothing(self) -> None:
        result = self.engine(real=False).execute(self.profile)
        self.assertEqual((result.status, self.runner.commands), ("completed", []))
        messages = " ".join(step["message"] for step in result.step_results)
        self.assertIn("nmcli", messages)
        self.assertIn("dry run", messages.lower())
        self.assertIn("TRUST_NOT_CHECKED", (self.work / "trust_status.txt").read_text(encoding="utf-8"))

    def test_apply_os_needs_linux_and_root(self) -> None:
        for platform, uid in (("darwin", 0), ("linux", 1000)):
            with mock.patch("sys.platform", platform), mock.patch("os.geteuid", return_value=uid, create=True):
                with self.subTest(platform=platform), self.assertRaises(PermissionError):
                    OsCommands.for_this_machine(apply=True)
        with (
            mock.patch("meridian_pos.provisioning.os_commands.sys.platform", "linux"),
            mock.patch.dict(os.environ, {"ANDROID_ROOT": "/system"}),
        ):
            with self.assertRaisesRegex(PermissionError, "Android"):
                OsCommands.for_this_machine(apply=True)
        self.assertFalse(OsCommands.for_this_machine(apply=False).apply)

    def test_root_uses_only_folders_that_root_controls(self) -> None:
        """Another user could put a link or a forged run into a folder that is not root's own."""
        root, user = 0, 1000
        safe = {"/": (root, 0o755), "/var": (root, 0o755), "/var/state": (root, 0o755)}

        def check(changes: dict[str, tuple[int, int]], folder: str = "/var/state") -> None:
            known = {**safe, **changes}

            def fake_lstat(path: Path) -> os.stat_result:
                name = path.as_posix().removeprefix(path.drive)  # Windows adds a drive to "/var".
                if name not in known:
                    raise FileNotFoundError(path)
                uid, mode = known[name]
                return os.stat_result((stat.S_IFDIR | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

            with mock.patch.object(Path, "lstat", fake_lstat), mock.patch.object(Path, "resolve", lambda path: path):
                require_root_folder(Path(folder))

        check({})
        check({}, "/var/state/not-there-yet")
        for changes in ({"/var/state": (user, 0o755)}, {"/var/state": (root, 0o775)}, {"/var": (root, 0o1777)}):
            with self.subTest(changes=changes), self.assertRaises(PermissionError):
                check(changes)

    @unittest.skipIf(sys.platform == "win32", "links need extra rights on Windows")
    def test_root_folder_must_not_be_a_link(self) -> None:
        self.work.mkdir()
        link = self.work / "link"
        link.symlink_to("/")
        with self.assertRaisesRegex(PermissionError, "link"):
            require_root_folder(link)

    def test_apply_os_checks_the_folders_before_it_opens_them(self) -> None:
        state = self.work / "state"
        base = ["--config", str(ROOT / "config" / "store_default.ini"), "--db", str(state / "state.db")]
        touch = [*base, "touch-calibrate", "--device", "Panel", "--reset", "--apply-os"]
        resume = [*base, "provision-resume", "--apply-os", "--work-dir", str(self.work / "other")]
        with (
            mock.patch.object(OsCommands, "for_this_machine", return_value=OsCommands(platform="linux")),
            mock.patch("sys.platform", "linux"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with mock.patch("meridian_pos.cli.require_root_folder", side_effect=PermissionError("not root's")) as check:
                self.assertEqual(main(touch), 1)
                self.assertFalse(self.work.exists())
            with mock.patch("meridian_pos.cli.require_root_folder") as check:
                self.assertEqual(main(resume), 0)
                self.assertEqual([call.args[0] for call in check.call_args_list], [state, self.work / "other"])
                self.assertEqual(main(touch), 0)
        close_log_files()
        self.assertTrue((state / "logs" / "meridian_pos.log").is_file())  # Not in log_dir, which another user owns.

    def test_windows_folder_must_be_closed_to_the_service_account(self) -> None:
        closed = "O:BAD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        opened = f"{closed}(A;OICI;0x1301bf;;;S-1-5-21-1-2-3-1005)"
        base = self.work.resolve()
        (base / "state").mkdir(parents=True)
        for sddl in ({base / "state": closed}, {base / "state": opened}):
            with (
                self.subTest(sddl=sddl),
                mock.patch("meridian_pos.provisioning.os_commands.read_sddl", side_effect=sddl.__getitem__) as read,
            ):
                for folder in (base / "state", base / "state" / "not" / "there-yet"):  # The nearest one that exists counts.
                    if opened in sddl.values():
                        with self.assertRaisesRegex(PermissionError, "other users can use"):
                            require_administrators_folder(folder)
                    else:
                        require_administrators_folder(folder)
                self.assertEqual([call.args[0] for call in read.call_args_list], [base / "state"] * 2)

    @unittest.skipIf(sys.platform == "win32", "links need extra rights on Windows")
    def test_windows_folder_must_not_be_a_link(self) -> None:
        self.work.mkdir()
        link = self.work.resolve() / "link"
        link.symlink_to("/")
        with self.assertRaisesRegex(PermissionError, "link"):
            require_administrators_folder(link)

    def test_apply_os_on_windows_checks_the_folders_before_it_opens_them(self) -> None:
        prov = self.work / "MeridianPOS" / "provisioning"
        state = prov / "state"
        other = prov / "other"
        base = ["--config", str(ROOT / "config" / "store_default.ini"), "--db", str(state / "state.db")]
        command = [*base, "provision-resume", "--apply-os", "--work-dir", str(other)]
        outside = ["--config", str(ROOT / "config" / "store_default.ini"), "--db", str(self.work / "data" / "pos.db"), "provision-resume", "--apply-os"]
        with (
            mock.patch.object(OsCommands, "for_this_machine", return_value=OsCommands(platform="win32")),
            mock.patch("meridian_pos.cli.sys.platform", "win32"),
            mock.patch.dict(os.environ, {"ProgramData": str(self.work)}),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(outside), 1)
            self.assertFalse(self.work.exists())
            with mock.patch("meridian_pos.cli.require_administrators_folder", side_effect=PermissionError("open")):
                self.assertEqual(main(command), 1)
                self.assertFalse(self.work.exists())
            with mock.patch("meridian_pos.cli.require_administrators_folder") as check:
                self.assertEqual(main(command), 0)
                self.assertEqual([call.args[0] for call in check.call_args_list], [state, other])
        close_log_files()

    def test_organizational_unit_stays_on_one_line(self) -> None:
        raw = json.loads((PROFILES / "sample_kvs.json").read_text(encoding="utf-8"))
        raw["domain"]["organizational_unit"] = "OU=KVS\nTRUST_VERIFIED"
        with self.assertRaisesRegex(ValueError, "organizational unit"):
            DeviceProfile.from_dict(raw)

    def test_windows_tools_run_by_full_path(self) -> None:
        def system_tool(name: str) -> Path:
            if name != "netsh":
                raise FileNotFoundError(name)
            return Path("/System32/netsh.exe")

        done = subprocess.CompletedProcess([], 0, "", "")
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("meridian_pos.provisioning.os_commands.system_tool", system_tool),
            mock.patch("meridian_pos.provisioning.os_commands.subprocess.run", return_value=done) as run,
        ):
            commands = OsCommands(apply=True)
            commands.run("netsh", "interface")
            self.assertEqual(run.call_args.args[0], [str(Path("/System32/netsh.exe")), "interface"])
            self.assertEqual((commands.has("netsh"), commands.has("nltest")), (True, False))
            with self.assertRaises(FileNotFoundError):
                commands.run("nltest")

    def test_network_manager_commands(self) -> None:
        self.assertEqual(self.engine().execute(self.profile).status, "completed")
        self.assertIn(
            "nmcli connection modify meridian-eth0 ipv4.method manual ipv4.addresses 192.0.2.21/24 "
            "ipv4.gateway 192.0.2.1 ipv4.dns 192.0.2.53,192.0.2.54",
            self.lines(),
        )
        self.assertIn("nmcli connection up meridian-eth0", self.lines())
        self.assertIn("xrandr --output HDMI-1 --mode 1920x1080 --pos 0x0 --primary", self.lines())

    def test_failed_network_change_is_undone(self) -> None:
        self.runner = FakeRunner(failures=("nmcli connection show", "nmcli connection up"))
        result = self.engine().execute(self.profile)
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.lines()[-1], "nmcli connection delete meridian-eth0")

    def test_netplan_is_the_fallback_and_restores_its_file(self) -> None:
        folder = self.work / "netplan"
        folder.mkdir(parents=True)
        target = folder / "90-meridian.yaml"
        self.assertEqual(self.engine(tools=("netplan", "xrandr")).execute(self.profile).status, "completed")
        written = target.read_text(encoding="utf-8")
        self.assertIn('addresses: ["192.0.2.21/24"]', written)
        if os.name == "posix":
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertIn("netplan apply", self.lines())
        target.write_text("old", encoding="utf-8")
        failing = FakeRunner(failures=("netplan generate",))
        self.assertEqual(self.engine(tools=("netplan",), runner=failing).execute(self.profile).status, "failed")
        self.assertEqual(target.read_text(encoding="utf-8"), "old")

    def test_trust_is_verified_only_after_a_real_check(self) -> None:
        trust = self.work / "trust_status.txt"
        self.engine().execute(self.profile)
        self.assertIn("TRUST_VERIFIED", trust.read_text(encoding="utf-8"))
        self.assertIn("adcli testjoin --domain=store.example", self.lines())
        for runner in (FakeRunner(failures=("adcli",), output=self.runner.output), FakeRunner(output={"realm": ""})):
            result = self.engine(runner=runner).execute(self.profile)
            self.assertEqual(result.status, "failed")
            self.assertIn("TRUST_FAILED", trust.read_text(encoding="utf-8"))

    def test_names_cannot_become_options(self) -> None:
        raw = json.loads((PROFILES / "sample_kvs.json").read_text(encoding="utf-8"))
        for section, name in (("network", "interface_name"), ("displays", "name"), ("domain", "domain_name")):
            changed = json.loads(json.dumps(raw))
            (changed[section][0] if section == "displays" else changed[section])[name] = "--help"
            with self.subTest(section=section), self.assertRaises(ValueError):
                DeviceProfile.from_dict(changed)

    def test_all_profiles_load(self) -> None:
        roles = {DeviceProfile.from_json_file(path).device_role for path in PROFILES.glob("*.json")}
        self.assertEqual(roles, {"POS", "KVS", "ORB", "CSO"})

    def test_windows_provisioning_plugins_and_touch(self) -> None:
        from meridian_pos.provisioning.touch import apply_calibration

        win_runner = FakeRunner()
        win_touch_dir = self.work / "win_touch"
        os_dry = OsCommands(
            apply=False,
            runner=win_runner,
            find_tool=lambda name: f"C:\\Windows\\System32\\{name}.exe",
            platform="win32",
            windows_touch_dir=win_touch_dir,
        )
        dry_res = ProvisioningEngine(self.db, AuditLogger(self.db), self.work, os_dry).execute(self.profile)
        self.assertEqual(dry_res.status, "completed")
        dry_msg = " ".join(s["message"] for s in dry_res.step_results)
        self.assertIn("netsh interface ip set address", dry_msg)
        self.assertIn("MeridianWayStation", dry_msg)
        self.assertEqual(win_runner.commands, [])

        os_real = OsCommands(
            apply=True,
            runner=win_runner,
            find_tool=lambda name: f"C:\\Windows\\System32\\{name}.exe",
            platform="win32",
            windows_touch_dir=win_touch_dir,
        )
        real_res = ProvisioningEngine(self.db, AuditLogger(self.db), self.work, os_real).execute(self.profile)
        self.assertEqual(real_res.status, "completed")
        cmds = [" ".join(c) for c in win_runner.commands]
        self.assertTrue(any(c.startswith("netsh interface ip set address name=eth0 source=static") for c in cmds))
        self.assertIn("nltest /sc_verify:store.example", cmds)
        self.assertIn("schtasks /Query /TN MeridianWayStation", cmds)
        self.assertTrue((self.work / "display_layout.json").is_file())

        summary = apply_calibration(os_real, "USB Touch", (1.0, 0.0, 0.0, 0.0, 1.0, 0.0))
        self.assertIn("Calibration saved in", summary)
        self.assertTrue((win_touch_dir / "meridian-touch-usb-touch.json").is_file())


class TestResume(ProvisioningTestCase):
    def test_resume_continues_without_repeating_steps(self) -> None:
        applied: list[str] = []
        state = {"reboot": True}

        def recording(name: str) -> ProvisioningPlugin:
            class Plugin(ProvisioningPlugin):
                def apply(self, ctx) -> str:
                    if name == "identity" and state["reboot"]:
                        raise RebootNow
                    applied.append(name)
                    if name == "network":
                        ctx.request_reboot("network changed")
                    return name

            Plugin.name = name
            return Plugin()

        def engine() -> ProvisioningEngine:
            built = self.engine(real=False)
            for task in self.profile.tasks:
                built.register_plugin(recording(task.plugin))
            return built

        boot = self.work.parent / "boot_id"
        boot.write_text("boot-1", encoding="utf-8")
        boot_id = mock.patch("meridian_pos.provisioning.plugins.BOOT_ID_FILE", boot)
        boot_id.start()
        self.addCleanup(boot_id.stop)
        with self.assertRaises(RebootNow):
            engine().execute(self.profile)
        self.assertEqual(applied, ["network", "display"])
        state["reboot"] = False
        boot.write_text("boot-2", encoding="utf-8")
        result = engine().resume()
        self.assertEqual(result.status, "completed")
        self.assertEqual(applied, [task.plugin for task in self.profile.tasks])
        self.assertEqual(len(result.step_results), len(self.profile.tasks))
        self.assertFalse((self.work / "reboot.flag").exists())
        self.assertIsNone(engine().resume())
        with self.db.transaction() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT status FROM provisioning_runs")], ["completed"])

    def test_failed_step_can_be_resumed(self) -> None:
        self.runner.failures = ("adcli",)
        self.assertEqual(self.engine().execute(self.profile).status, "failed")
        self.runner.failures = ()
        self.runner.commands.clear()
        self.assertEqual(self.engine().resume().status, "completed")
        self.assertFalse(any(line.startswith("nmcli") for line in self.lines()))

    def test_dry_run_cannot_be_resumed_as_a_real_run(self) -> None:
        self.profile = DeviceProfile.from_dict(
            {**json.loads((PROFILES / "sample_kvs.json").read_text(encoding="utf-8")), "tasks": [
                {"order": 1, "plugin": "network", "critical": True},
                {"order": 2, "plugin": "missing", "critical": True},
            ]}
        )  # fmt: skip
        self.assertEqual(self.engine(real=False).execute(self.profile).status, "failed")
        with self.assertRaisesRegex(ValueError, "dry run"):
            self.engine().resume()
        self.assertEqual(self.runner.commands, [])

    def test_real_run_cannot_be_completed_by_a_dry_run(self) -> None:
        self.runner.failures = ("adcli",)
        self.assertEqual(self.engine().execute(self.profile).status, "failed")
        with self.assertRaisesRegex(ValueError, "--apply-os"):
            self.engine(real=False).resume()
        self.assertIn("TRUST_FAILED", (self.work / "trust_status.txt").read_text(encoding="utf-8"))
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT status FROM provisioning_runs").fetchone()[0], "failed")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM terminals").fetchone()[0], 0)

    def test_flag_stays_while_a_step_is_left(self) -> None:
        self.runner.failures = ("adcli",)
        self.engine().execute(self.profile)
        flag = self.work / "reboot.flag"
        flag.write_text("network changed\nearlier-boot\n", encoding="utf-8")
        self.assertEqual(self.engine().resume().status, "failed")
        self.assertTrue(flag.exists())  # The next boot must try again.
        self.runner.failures = ()
        self.assertTrue(self.engine().resume().reboot_required)  # The trust step asks for a new restart.
        self.assertTrue(flag.exists())

    def test_flag_stays_until_the_machine_restarts(self) -> None:
        boot = self.work / "boot_id"
        self.work.mkdir()
        boot.write_text("boot-1", encoding="utf-8")
        with mock.patch("meridian_pos.provisioning.plugins.BOOT_ID_FILE", boot):
            result = self.engine().execute(self.profile)
            self.assertTrue(result.reboot_required)
            self.engine().resume()
            self.assertTrue((self.work / "reboot.flag").exists())
            boot.write_text("boot-2", encoding="utf-8")
            self.engine().resume()
            self.assertFalse((self.work / "reboot.flag").exists())


if __name__ == "__main__":
    unittest.main()

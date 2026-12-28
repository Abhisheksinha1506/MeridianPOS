"""Tests for the display login, touch mapping, touch calibration, and the kiosk files."""

from __future__ import annotations

import contextlib
import io
import json
import os
import select
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from meridian_pos.cli import build_parser, main
from meridian_pos.core import Role
from meridian_pos.core.security import decode_token
from meridian_pos.provisioning import DeviceProfile, OsCommands
from meridian_pos.provisioning.touch import (
    IDENTITY,
    TARGETS,
    apply_calibration,
    calibration_command,
    calibration_matrix,
    check_matrix,
)

from .support import CONFIG_PATH, close_log_files
from .test_updates_and_provisioning import PROFILES, FakeRunner, ProvisioningTestCase
from .test_web_and_kitchen import WebTestCase

ELO = "Elo Touch Solutions Touch Screen"


def reported(matrix: tuple[float, ...]) -> list[list[float]]:
    """Return what a panel reports for the targets if `matrix` is the correction it needs."""
    a, b, c, d, e, f = matrix
    det = a * e - b * d
    return [[(e * (x - c) - b * (y - f)) / det, (a * (y - f) - d * (x - c)) / det] for x, y in TARGETS]


class TestDisplayLogin(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.pos.auth.register_user("screen1", "synth-pass", Role.DISPLAY)
        self.screen = self.login("screen1")

    def test_only_kitchen_screens_are_allowed(self) -> None:
        allowed = {("GET", "/api/me"), ("GET", "/api/kitchen"), ("POST", "/api/workflows/execute"), ("POST", "/api/login")}
        for method, path in self.web.api_routes():
            if (method, path) in allowed:
                continue
            with self.subTest(path=path):
                body = {} if method == "POST" else None
                self.assertEqual(self.request(method, path, body, self.screen)[0], 403)
        for workflow in self.web.state._workflows:
            if workflow != "BumpOrder":
                with self.subTest(workflow=workflow):
                    status, _ = self.request("POST", "/api/workflows/execute", {"workflow": workflow}, self.screen)
                    self.assertEqual(status, 403)

    def test_display_can_bump_orders(self) -> None:
        self.assertEqual(self.sale()[0], 200)
        self.assertEqual(self.request("GET", "/api/me", token=self.screen)[1]["role"], "display")
        order = self.request("GET", "/api/kitchen?screen=KVS", token=self.screen)[1]["orders"][0]
        params = {"order_id": order["order_id"], "from_status": "queued"}
        status, body = self.request("POST", "/api/workflows/execute", {"workflow": "BumpOrder", "params": params}, self.screen)
        self.assertEqual((status, body["status"]), (200, "preparing"))

    def test_display_cannot_approve(self) -> None:
        status, _ = self.sale(discount={"paise": 100}, approver={"username": "screen1", "password": "synth-pass"})
        self.assertEqual(status, 403)

    def test_session_length_follows_the_stored_role(self) -> None:
        def hours(username: str) -> float:
            body = {"username": username, "password": "synth-pass", "ttl_minutes": 99999, "role": "display"}
            token = decode_token(self.request("POST", "/api/login", body)[1]["token"])
            return (datetime.fromisoformat(token.expires_at) - datetime.now(timezone.utc)) / timedelta(hours=1)

        self.assertAlmostEqual(hours("screen1"), 16, places=1)
        for username in ("cash1", "boss1", "tech1"):
            self.assertAlmostEqual(hours(username), 1, places=1)
        # The console session of the CLI is not a web login and still covers a shift.
        console = datetime.fromisoformat(self.pos.auth.authenticate("cash1", "synth-pass").expires_at)
        self.assertAlmostEqual((console - datetime.now(timezone.utc)) / timedelta(hours=1), 8, places=1)

    def test_disabled_display_loses_its_session(self) -> None:
        self.pos.auth.deactivate_user("screen1")
        self.assertEqual(self.request("GET", "/api/kitchen", token=self.screen)[0], 401)


class TestRejectedRequests(WebTestCase):
    def test_body_is_read_before_a_request_is_rejected(self) -> None:
        """Closing with unread data resets the connection, and the client may never see the 401."""
        for path, code in (("/api/sales", b"401"), ("/nothing", b"404")):
            with self.subTest(path=path), socket.create_connection(("127.0.0.1", self.web.port), timeout=5) as client:
                client.sendall(f"POST {path} HTTP/1.1\r\nHost: till\r\nContent-Length: 2\r\n\r\n".encode())
                self.assertEqual(select.select([client], [], [], 0.3)[0], [], "answered before the body arrived")
                client.sendall(b"{}")
                self.assertIn(code, client.recv(4096).split(b"\r\n")[0])


class TestTouchMapping(ProvisioningTestCase):
    def touch_profile(self, device: str = ELO) -> DeviceProfile:
        raw = json.loads((PROFILES / "sample_kvs.json").read_text(encoding="utf-8"))
        raw["displays"][0]["touch_device"] = device
        return DeviceProfile.from_dict(raw)

    def message(self, result) -> str:
        return next(step for step in result.step_results if step["plugin"] == "display")["message"]

    def test_touch_is_mapped_after_the_layout(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("WAYLAND_DISPLAY", None)
            result = self.engine(tools=("nmcli", "xrandr", "xinput")).execute(self.touch_profile())
        self.assertEqual(result.status, "completed")
        mapping = ["xinput", "map-to-output", ELO, "HDMI-1"]
        layout = next(i for i, command in enumerate(self.runner.commands) if command[0] == "xrandr")
        self.assertEqual(self.runner.commands[layout + 1], mapping)

    def test_dry_run_prints_a_quoted_command(self) -> None:
        result = self.engine(real=False).execute(self.touch_profile())
        self.assertIn(f"xinput map-to-output '{ELO}' HDMI-1", self.message(result))
        self.assertEqual(self.runner.commands, [])

    def test_wayland_says_that_touch_is_not_mapped(self) -> None:
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}):
            result = self.engine().execute(self.touch_profile())
        self.assertIn("NOT mapped", self.message(result))
        self.assertFalse(any(line.startswith("xinput") for line in self.lines()))

    def test_missing_xinput_is_reported(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("WAYLAND_DISPLAY", None)
            result = self.engine(tools=("nmcli", "xrandr")).execute(self.touch_profile())
        self.assertIn("xinput", self.message(result))
        self.assertIn("not installed", self.message(result))

    def test_unsafe_device_names_are_refused(self) -> None:
        for name in ("--help", 'Elo" RUN+="x', "Elo\nx", "Elo*", " Elo", "x" * 200):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.touch_profile(name)

    def test_sample_profile_names_a_touch_device(self) -> None:
        profile = DeviceProfile.from_json_file(PROFILES / "sample_pos.json")
        self.assertEqual([d.touch_device for d in profile.displays], [ELO, ""])


class TestCalibration(unittest.TestCase):
    def test_known_corrections_are_found(self) -> None:
        for matrix in (IDENTITY, (1.1, 0, -0.05, 0, 0.95, 0.02), (0, -1, 1, 1, 0, 0), (-1, 0, 1, 0, 1, 0), (1, 0.03, 0, -0.02, 1, 0)):
            with self.subTest(matrix=matrix):
                for found, expected in zip(calibration_matrix(reported(matrix)), matrix, strict=True):
                    self.assertAlmostEqual(found, expected, places=5)

    def test_bad_points_are_refused(self) -> None:
        good = [list(t) for t in TARGETS]
        nan, inf = float("nan"), float("inf")
        for points in (
            good[:2], [*good, [0.5, 0.5]], [good[0], good[0], good[2]], [[0.1, 0.1], [0.5, 0.5], [0.9, 0.9]],
            [[nan, 0.1], *good[1:]], [[inf, 0.1], *good[1:]], [["0.1", 0.1], *good[1:]], [[True, 0.1], *good[1:]],
            [[0.0, 0.1], *good[1:]], [[0.1, 1.0], *good[1:]], [[0.1], *good[1:]], [None, *good[1:]],
            [[0.4, 0.4], [0.6, 0.5], [0.5, 0.6]],
        ):  # fmt: skip
            with self.subTest(points=points), self.assertRaises(ValueError):
                calibration_matrix(points)

    def test_bad_matrices_are_refused(self) -> None:
        for matrix in ((1, 0, 0, 0, 1), (0, 0, 0, 0, 0, 0), (9, 0, 0, 0, 1, 0), (float("nan"), 0, 0, 0, 1, 0), (1, 0, 0.5, 0, 1, 0)):
            with self.subTest(matrix=matrix), self.assertRaises(ValueError):
                check_matrix(matrix)

    def test_printed_command_is_accepted_by_the_cli(self) -> None:
        import shlex

        command = calibration_command(ELO, (1.0, -0.000001, -0.05, 0.0, 0.95, 0.02))
        self.assertTrue(command.startswith("meridian-pos touch-calibrate "))
        args = build_parser().parse_args(shlex.split(command)[1:])
        self.assertEqual((args.device, args.apply_os), (ELO, True))
        self.assertEqual(args.matrix, [1.0, -0.000001, -0.05, 0.0, 0.95, 0.02])

    def test_apply_sets_x_and_survives_a_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            commands = OsCommands(
                apply=True, runner=runner, find_tool=lambda name: name, udev_dir=Path(tmp), platform="linux"
            )
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                os.environ.pop("WAYLAND_DISPLAY", None)
                apply_calibration(commands, f"pointer:{ELO}", (1, 0, -0.05, 0, 1, 0))
            self.assertEqual(
                runner.commands[0],
                ["xinput", "set-prop", f"pointer:{ELO}", "libinput Calibration Matrix",
                 "1.000000", "0.000000", "-0.050000", "0.000000", "1.000000", "0.000000", "0", "0", "1"],
            )  # fmt: skip
            self.assertIn(["udevadm", "control", "--reload"], runner.commands)
            [rule] = Path(tmp).glob("*.rules")
            text = rule.read_text(encoding="utf-8")
            self.assertIn(f'ATTRS{{name}}=="{ELO}"', text)
            self.assertIn('ENV{LIBINPUT_CALIBRATION_MATRIX}="1.000000 0.000000 -0.050000 0.000000 1.000000 0.000000"', text)
            # A second panel keeps the first one's rule.
            apply_calibration(commands, "Other Panel", IDENTITY)
            self.assertEqual(len(list(Path(tmp).glob("*.rules"))), 2)

    def test_dry_run_changes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeRunner()
            text = apply_calibration(OsCommands(runner=runner, udev_dir=Path(tmp)), ELO, IDENTITY)
            self.assertIn("Dry run", text)
            self.assertEqual((runner.commands, list(Path(tmp).iterdir())), ([], []))

    def test_cli_reset_is_a_dry_run_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "store.ini"
            config.write_text(CONFIG_PATH.read_text(encoding="utf-8").replace("= data/", f"= {tmp}/"), encoding="utf-8")
            base = ["--config", str(config), "--db", f"{tmp}/pos.db", "touch-calibrate", "--device"]
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(main([*base, ELO, "--reset"]), 0)
                self.assertEqual(main([*base, "Elo*", "--reset"]), 1)
            close_log_files()
            self.assertIn("Dry run", out.getvalue())


class TestCalibrationApi(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tech = self.login("tech1")

    def test_technician_gets_a_command(self) -> None:
        status, body = self.request("GET", "/api/touch/calibration", token=self.tech)
        self.assertEqual((status, body["targets"]), (200, [list(t) for t in TARGETS]))
        points = reported((1.1, 0, -0.05, 0, 1, 0))
        status, body = self.request("POST", "/api/touch/calibration", {"device": ELO, "points": points}, self.tech)
        self.assertEqual(status, 200, body)
        self.assertAlmostEqual(body["matrix"][0], 1.1, places=5)
        events = [e for e in self.pos.audit.query() if e["action"] == "touch_calibration"]
        self.assertEqual(events, [])  # Only an accepted calibration is recorded.
        status, body = self.request("POST", "/api/touch/calibration", {"device": ELO, "points": points, "accept": True}, self.tech)
        self.assertEqual(status, 200, body)
        self.assertIn("touch-calibrate", body["command"])
        [event] = [e for e in self.pos.audit.query() if e["action"] == "touch_calibration"]
        self.assertEqual(event["actor"], "tech1")
        self.assertIn(ELO, event["detail"])

    def test_bad_input_and_roles(self) -> None:
        points = [list(t) for t in TARGETS]
        path = "/api/touch/calibration"
        for token in (self.cash_token, self.boss_token):
            self.assertEqual(self.request("POST", path, {"device": ELO, "points": points}, token)[0], 403)
        self.assertEqual(self.request("POST", path, {"device": "a;*", "points": points}, self.tech)[0], 400)
        raw = b'{"device": "Elo", "points": [[NaN, 0.1], [0.9, 0.5], [0.5, 0.9]]}'
        self.assertEqual(self.request("POST", path, token=self.tech, raw=raw)[0], 400)


if __name__ == "__main__":
    unittest.main()

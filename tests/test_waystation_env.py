"""Server options from waystation.env, which systemd reads on Linux and MeridianPOS itself on Windows."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
from unittest import mock

from meridian_pos.cli import main
from tests.test_foundation import TempDirTestCase

ROOT = Path(__file__).resolve().parents[1]


class TestWaystationEnv(TempDirTestCase):
    def run_server(self, text: str | None, *options: str, encoding: str = "utf-8") -> tuple[int, str, mock.Mock]:
        """Run the waystation command with the server replaced. Returns exit code, error text, and the server class."""
        path = self.tmp / "waystation.env"
        if text is not None:
            path.write_text(text, encoding=encoding)
        base = ["--config", str(ROOT / "config" / "store_default.ini"), "--db", str(self.tmp / "data" / "store.db")]
        errors = io.StringIO()
        with (
            contextlib.redirect_stderr(errors),
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch("meridian_pos.cli.configure_file_logging"),
            mock.patch("meridian_pos.cli.IDCSender"),
            mock.patch("meridian_pos.cli.signal.signal"),
            mock.patch("meridian_pos.cli.threading.Event"),
            mock.patch("meridian_pos.cli.server_tls_context") as self.tls,
            mock.patch("meridian_pos.cli.WayStationServer") as server,
        ):
            try:
                code = main([*base, "waystation", "--env-file", str(path), *options])
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, errors.getvalue(), server

    def test_address_and_windows_paths(self) -> None:
        text = (
            "# comment\n\nOTHER=1\n"
            r'WAYSTATION_ARGS=--host 0.0.0.0 --port 8443 --tls-cert C:\ProgramData\MeridianPOS\config\server.crt '
            r'--tls-key "C:\My Keys\server.key"' + "\n"
        )
        for encoding in ("utf-8", "utf-8-sig"):  # PowerShell 5.1 and Notepad can write a byte-order mark.
            with self.subTest(encoding=encoding):
                code, errors, server = self.run_server(text, encoding=encoding)
                self.assertEqual((code, errors), (0, ""))
                self.assertEqual(server.call_args.args[2:4], ("0.0.0.0", 8443))
                self.tls.assert_called_once_with(r"C:\ProgramData\MeridianPOS\config\server.crt", r"C:\My Keys\server.key")

    def test_whole_value_in_quotes_and_empty_value(self) -> None:
        """systemd accepts both, so the same file must work here."""
        for text, port in (('WAYSTATION_ARGS="--port 8081"\n', 8081), ("WAYSTATION_ARGS=\n", 8080)):
            with self.subTest(text=text):
                code, _, server = self.run_server(text)
                self.assertEqual(code, 0)
                self.assertEqual(server.call_args.args[2:4], ("127.0.0.1", port))

    def test_mistakes_stop_the_server_with_a_reason(self) -> None:
        for text, reason in (
            (None, "waystation.env"),
            ("", "WAYSTATION_ARGS"),
            ("#WAYSTATION_ARGS=--port 8081\n", "WAYSTATION_ARGS"),
            ("WAYSTATION_ARGS=--prot 8081\n", "--prot"),
            ("WAYSTATION_ARGS=--port abc\n", "abc"),
            ('WAYSTATION_ARGS=--tls-cert "C:\\open\n', "quot"),
            ("WAYSTATION_ARGS=--env-file other.env\n", "--env-file"),
        ):
            with self.subTest(text=text):
                code, errors, server = self.run_server(text)
                self.assertNotEqual(code, 0)
                self.assertIn(reason, errors)
                server.assert_not_called()

    def test_other_options_beside_the_file_are_refused(self) -> None:
        for options in (("--port", "8080"), ("--host", "127.0.0.1")):
            with self.subTest(options=options):
                code, errors, server = self.run_server("WAYSTATION_ARGS=--port 8081\n", *options)
                self.assertNotEqual(code, 0)
                self.assertIn("--env-file", errors)
                server.assert_not_called()

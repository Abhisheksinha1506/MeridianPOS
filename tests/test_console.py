"""Tests for the interactive cashier console and user administration commands."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from meridian_pos.cli import main
from meridian_pos.core import DBAuthManager, DatabaseManager, Role, load_store_config
from meridian_pos.runtime import RegisterConsole, build_services

from .support import close_log_files

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "store_default.ini"
SECRET = b"console-test-secret-0123456789abcdef"
PASSWORD = "synth-pass-1"


class ConsoleTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.db = DatabaseManager(":memory:")
        self.addCleanup(self.db.close)
        config = replace(load_store_config(CONFIG_PATH), payment_mode="simulated")
        self.services = build_services(self.db, config, SECRET)
        self.services.catalog.seed_sample_qsr_catalog()
        self.services.auth.register_user("cashier1", PASSWORD, Role.CASHIER)
        self.services.auth.register_user("boss1", PASSWORD, Role.SUPERVISOR)
        self.console = RegisterConsole(self.services, stdout=io.StringIO(), read_password=lambda _: PASSWORD)

    def run_line(self, line: str) -> str:
        self.console.stdout = io.StringIO()
        self.console.onecmd(line)
        return self.console.stdout.getvalue()

    def rows(self, sql: str) -> list:
        with self.db.transaction() as conn:
            return conn.execute(sql).fetchall()


class TestRegisterConsole(ConsoleTestCase):
    def test_full_cash_session(self) -> None:
        self.assertIn("cashier1", self.run_line("login cashier1"))
        self.assertIn("INR 500.00", self.run_line("open-shift 50000 2026-12-27"))
        self.assertIn("Classic Veg Burger", self.run_line("items"))
        self.run_line("add QSR-BGR-01 2")
        self.run_line("add QSR-BEV-01")
        self.run_line("add QSR-FRY-01")
        self.run_line("remove QSR-FRY-01")
        self.assertIn("INR 334.60", self.run_line("cart"))
        out = self.run_line("pay-cash 35000")
        self.assertIn("FY26-27/000001", out)
        self.assertIn("INR 15.40", out)
        self.assertIn("empty", self.run_line("cart"))
        self.assertIn("FY26-27/000001", self.run_line("reprint"))
        self.assertIn("FY26-27/000001", self.run_line("reprint FY26-27/000001"))
        out = self.run_line("close-shift 83400")
        self.assertIn("INR 834.60", out)
        self.assertIn("difference INR -0.60", out)
        self.assertEqual(self.rows("SELECT status FROM shifts")[0]["status"], "closed")

    def test_commands_need_login_and_shift(self) -> None:
        self.assertIn("Error: Log in first", self.run_line("open-shift"))
        self.run_line("login cashier1")
        self.run_line("add QSR-BGR-01")
        self.assertIn("Error: Open a shift first", self.run_line("pay-cash 20000"))
        self.run_line("logout")
        self.assertIn("Error: Log in first", self.run_line("add QSR-BGR-01"))

    def test_bad_input_is_one_clear_line(self) -> None:
        self.run_line("login cashier1")
        for line in ("add NOPE", "add QSR-BGR-01 x", "add", "pay-cash 1.5", "open-shift -1", "nonsense", "reprint X"):
            with self.subTest(line=line):
                out = self.run_line(line)
                self.assertTrue(out.startswith("Error: "), out)
                self.assertEqual(out.count("\n"), 1)

    def test_wrong_password_does_not_log_in(self) -> None:
        self.console.read_password = lambda _: "wrong"
        self.assertIn("Error: ", self.run_line("login cashier1"))
        self.assertIn("Error: Log in first", self.run_line("add QSR-BGR-01"))

    def test_failed_payment_keeps_cart_and_retry_commits_once(self) -> None:
        self.run_line("login cashier1")
        self.run_line("open-shift 0 2026-12-27")
        self.run_line("add QSR-BGR-01")
        self.assertIn("Error: ", self.run_line("pay-cash 100"))
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=RuntimeError("disk full")):
            self.assertIn("disk full", self.run_line("pay-cash 20000"))
        self.assertIn("INR 126.00", self.run_line("cart"))
        self.assertIn("FY26-27/000001", self.run_line("pay-cash 20000"))
        self.assertEqual(len(self.rows("SELECT * FROM sales")), 1)

    def test_printer_failure_does_not_lose_or_repeat_the_sale(self) -> None:
        self.run_line("login cashier1")
        self.run_line("open-shift 0 2026-12-27")
        self.run_line("add QSR-BGR-01")
        with mock.patch.object(self.services.printer, "print_receipt", side_effect=OSError("paper jam")):
            out = self.run_line("pay-cash 20000")
        self.assertIn("Warning: ", out)
        self.assertIn("paper jam", out)
        self.assertIn("empty", self.run_line("cart"))
        self.run_line("reprint")
        self.assertEqual(len(self.services.printer.printed_receipts), 1)

    def test_modifiers_discount_and_split_payment(self) -> None:
        self.services.catalog.import_catalog(
            {
                "products": [
                    {
                        "sku": "BGR", "name": "Burger", "unit_price_paise": 10000, "gst_rate_bps": 500,
                        "modifiers": [{"id": "CHZ", "name": "Cheese", "price_delta_paise": 2000}],
                    }
                ]
            }
        )
        self.run_line("login cashier1")
        self.run_line("open-shift 0 2026-12-27")
        self.assertIn("CHZ", self.run_line("items"))
        self.assertIn("BGR+CHZ", self.run_line("add BGR 1 CHZ"))
        self.assertIn("Error: A discount needs a supervisor", self.run_line("discount order 10%"))
        self.assertIn("not authorized", self.run_line("discount order 10% cashier1"))
        self.assertIn("INR 113.40", self.run_line("discount order 10% boss1"))
        # The approval was for 10%. A cashier cannot use it for a larger discount.
        self.assertIn("Error: A discount needs a supervisor", self.run_line("discount order 90%"))
        with mock.patch.object(self.console, "read_password", return_value="wrong"):
            self.assertIn("Error: ", self.run_line("discount order 90% boss1"))
        self.assertIn("TOTAL INR 113.40", self.run_line("cart").replace("  ", " "))
        for line in ("discount order 7.555% boss1", "discount NOPE 10 boss1", "discount order x% boss1", "pay card"):
            self.assertTrue(self.run_line(line).startswith("Error: "), line)
        out = self.run_line("pay card 10000 cash 2000")
        self.assertIn("INR 6.60", out)
        self.assertIn("Card ", out)
        self.run_line("add BGR")
        self.assertIn("Error: ", self.run_line("discount order 10%"))  # Approval covers one sale only.

    def test_returns_cash_and_stock_commands(self) -> None:
        self.run_line("login boss1")
        self.assertIn("10 on hand", self.run_line("stock-adjust QSR-BGR-01 +10 delivery"))
        self.run_line("stock-threshold QSR-BGR-01 8")
        self.run_line("logout")
        self.run_line("login cashier1")
        self.run_line("open-shift 10000 2026-12-27")
        self.run_line("add QSR-BGR-01 2")
        self.assertIn("low stock: QSR-BGR-01", self.run_line("pay card 25200"))
        invoice = "FY26-27/000001"
        self.assertIn("needs supervisor", self.run_line(f'return {invoice} "cold" QSR-BGR-01=1'))
        self.assertIn("CN26-27/000001", self.run_line(f'return {invoice} "cold food" QSR-BGR-01=1 boss1'))
        self.assertIn("already has a return", self.run_line(f"void {invoice} mistake boss1"))
        self.assertIn(" 9", self.run_line("stock"))
        self.assertIn("not authorized", self.run_line("stock-adjust QSR-BGR-01 -1 x"))
        with mock.patch.object(self.console, "stdin", io.StringIO("cashier1\n")):
            self.assertIn("not authorized", self.run_line("cash paid_out 500 milk for tea"))
        with mock.patch.object(self.console, "stdin", io.StringIO("boss1\n")):
            self.assertIn("Recorded", self.run_line("cash paid_out 500 milk for tea"))
        self.assertIn("not authorized", self.run_line("x-report"))
        self.assertIn("Finished 0", self.run_line("finish-returns"))
        self.run_line("logout")
        self.run_line("login boss1")
        self.assertIn("Net: INR 126.00", self.run_line("x-report"))
        self.assertIn("difference INR 0.00", self.run_line("close-shift 9500"))

    def test_quit_warns_about_unpaid_cart(self) -> None:
        self.run_line("login cashier1")
        self.run_line("add QSR-BGR-01")
        self.assertFalse(self.console.onecmd("quit"))
        self.run_line("clear")
        self.assertTrue(self.console.onecmd("quit"))


class TestUserCommands(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "pos.db"
        self.enterContext(contextlib.chdir(tmp.name))

    def run_cli(self, *args: str, passwords: tuple[str, ...] = (), stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            mock.patch("getpass.getpass", side_effect=list(passwords)),
            mock.patch("sys.stdin", io.StringIO(stdin)),
        ):
            code = main(["--config", str(CONFIG_PATH), "--db", str(self.db_path), *args])
        close_log_files()
        return code, out.getvalue(), err.getvalue()

    def test_first_user_must_be_admin_and_later_users_need_admin(self) -> None:
        add = ("user-add", "--username")
        code, _, err = self.run_cli(*add, "cash1", "--role", "cashier", passwords=(PASSWORD, PASSWORD))
        self.assertEqual(code, 1)
        self.assertIn("first user must be an admin", err)
        self.assertEqual(self.run_cli(*add, "root1", "--role", "admin", passwords=(PASSWORD, PASSWORD))[0], 0)
        self.assertEqual(
            self.run_cli(*add, "cash1", "--role", "cashier", "--admin", "root1", passwords=("wrong",))[0], 1
        )
        self.assertEqual(
            self.run_cli(*add, "cash1", "--role", "cashier", "--admin", "root1", passwords=(PASSWORD,) * 3)[0], 0
        )
        self.assertEqual(
            self.run_cli(*add, "cash2", "--role", "cashier", "--admin", "cash1", passwords=(PASSWORD,) * 3)[0], 1
        )
        self.assertEqual(
            self.run_cli(*add, "cash1", "--role", "admin", "--admin", "root1", passwords=(PASSWORD,) * 3)[0], 1
        )
        self.assertEqual(
            self.run_cli("user-disable", "--username", "cash1", "--admin", "root1", passwords=(PASSWORD,))[0], 0
        )
        self.assertEqual(
            self.run_cli("user-disable", "--username", "root1", "--admin", "root1", passwords=(PASSWORD,))[0], 1
        )
        self.assertEqual(
            self.run_cli("user-enable", "--username", "cash1", "--admin", "root1", passwords=(PASSWORD,))[0], 0
        )
        self.assertEqual(
            self.run_cli(
                "user-password-reset", "--username", "cash1", "--admin", "root1", passwords=(PASSWORD, "new-pass-123", "new-pass-123")
            )[0],
            0,
        )
        db = DatabaseManager(self.db_path)
        try:
            token = DBAuthManager(db).authenticate("cash1", "new-pass-123")
            self.assertEqual(token.username, "cash1")
        finally:
            db.close()

    def test_catalog_import_needs_admin(self) -> None:
        sample = CONFIG_PATH.with_name("catalog_sample.json")
        self.run_cli("user-add", "--username", "root1", "--role", "admin", passwords=(PASSWORD, PASSWORD))
        command = ("catalog-import", "--file", str(sample), "--admin", "root1")
        self.assertEqual(self.run_cli(*command, passwords=("wrong",))[0], 1)
        code, out, _ = self.run_cli(*command, passwords=(PASSWORD,))
        self.assertEqual((code, out), (0, "Imported 5 product(s).\n"))
        self.assertEqual(self.run_cli("payment-review")[1], "0 payment(s) to check.\n")

    def test_register_command_runs_script_and_recovers_pending_sales(self) -> None:
        self.run_cli("user-add", "--username", "root1", "--role", "admin", passwords=(PASSWORD, PASSWORD))
        db = DatabaseManager(self.db_path)
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO sales (sale_id, idempotency_key, shift_id, terminal_id, business_date, operator, status, "
                "subtotal_paise, cgst_paise, sgst_paise, total_paise, items_json, created_at) "
                "VALUES ('s','k','x','IN00101-POS01','2026-12-27','root1','pending_payment',1,0,0,1,'[]','')"
            )
        db.close()
        code, out, err = self.run_cli("register", passwords=(PASSWORD,), stdin="login root1\nitems\nquit\n")
        self.assertEqual(code, 0)
        self.assertIn("Removed 1 unfinished sale", out)
        self.assertNotIn("[INFO]", err)

    def test_sale_demo_errors_are_one_line_and_never_touch_real_users(self) -> None:
        demo = ("sale-demo", "--scratch-db", str(self.db_path), "--date", "2026-12-27")
        self.assertEqual(self.run_cli(*demo)[0], 0)
        self.assertEqual(self.run_cli("fiscal-eod", "--date", "2026-12-27")[0], 0)
        code, _, err = self.run_cli(*demo)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("Error: ", err)

        self.db_path = self.db_path.with_name("real.db")
        self.run_cli("user-add", "--username", "root1", "--role", "admin", passwords=(PASSWORD, PASSWORD))
        self.assertEqual(self.run_cli("sale-demo", "--scratch-db", str(self.db_path))[0], 1)


if __name__ == "__main__":
    unittest.main()

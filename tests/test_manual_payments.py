"""Tests for card, UPI, and voucher payments that staff confirm by hand, and for their refunds."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from meridian_pos.core import SecurityError
from meridian_pos.peripherals import FiscalManager
from meridian_pos.peripherals.payment_driver import ManualPaymentTerminal, build_upi_qr_uri
from meridian_pos.peripherals.qr import encode_qr, qr_as_text
from meridian_pos.runtime import RegisterConsole, Tender, build_services
from meridian_pos.runtime.payments import PaymentHeld, TenderProcessor, clean_reference

from .support import DAY, SECRET, SaleTestCase
from .test_web_and_kitchen import WebTestCase

STORE = {"business_name": "Test Foods", "upi_id": "test.shop@example"}
UPI = Tender("upi", 12600, "512345678901")


class ManualTestCase(SaleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.pos.localization.configure("IN", STORE)
        self.pos = build_services(self.db, self.config, SECRET)
        self.assertIsInstance(self.pos.payment_terminal, ManualPaymentTerminal)  # The shipped default.
        self.payments = TenderProcessor(self.db, self.pos.payment_terminal, self.pos.audit)

    def fail_commit(self, tenders: list[Tender], key: str = "k1") -> None:
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=RuntimeError("disk full")):
            with self.assertRaisesRegex(PaymentHeld, "disk full .*customer has paid"):
                self.sell(self.cart(("BGR", 1)), tenders, key)

    def tenders(self) -> list[tuple]:
        return self.rows("SELECT tender_type, amount_paise, status, approval_code FROM sale_tenders ORDER BY rowid")


class TestManualSales(ManualTestCase):
    def test_sale_stores_and_prints_the_reference(self) -> None:
        reference = "HDFC-" + "9A" * 15
        receipt = self.sell(self.cart(("BGR", 2)), [UPI, Tender("card", 10000, reference), Tender("cash", 5000)])
        self.assertIn("UPI 512345678901:", receipt.receipt_text)
        self.assertIn(f"  Ref: {reference}", receipt.receipt_text)
        self.assertLessEqual(max(map(len, receipt.receipt_text.splitlines()[-10:])), 42)
        self.assertEqual({row[2] for row in self.tenders()}, {"settled"})
        self.assertEqual(receipt.change_paise, 2400)

    def test_reference_is_required_and_card_numbers_are_refused(self) -> None:
        for bad in ("", "123", "x" * 36, "a b c d", "4111111111111111", "4111-1111-1111-1111", "<b>1234</b>"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.sell(self.cart(("BGR", 1)), [Tender("card", 12600, bad)])
        self.assertEqual(self.rows("SELECT * FROM sales"), [])
        self.assertEqual(clean_reference(" ab12 "), "AB12")

    def test_upi_needs_the_stores_id_and_a_new_reference(self) -> None:
        self.sell(self.cart(("BGR", 1)), [UPI])
        with self.assertRaisesRegex(ValueError, "already used"):
            self.sell(self.cart(("BGR", 1)), [UPI], "k2")
        half = Tender("upi", 6300, "512345678902")
        with self.assertRaisesRegex(ValueError, "already used"):
            self.sell(self.cart(("BGR", 1)), [half, half], "k3")
        self.pos.localization.configure("IN", {"business_name": "Test Foods"})
        with self.assertRaisesRegex(ValueError, "UPI ID"):
            self.sell(self.cart(("BGR", 1)), [half, Tender("cash", 6300)], "k4")

    def test_failed_commit_keeps_the_payment_and_the_same_payment_finishes_the_sale(self) -> None:
        self.fail_commit([UPI])
        self.assertEqual(self.tenders(), [("upi", 12600, "void_failed", UPI.reference)])
        for other in (Tender("upi", 12600, "999999999999"), Tender("card", 12600, UPI.reference), Tender("cash", 12600)):
            with self.subTest(other=other), self.assertRaisesRegex(RuntimeError, "already has a confirmed UPI payment"):
                self.sell(self.cart(("BGR", 1)), [other])
        receipt = self.sell(self.cart(("BGR", 1)), [UPI])
        self.assertEqual(self.tenders(), [("upi", 12600, "settled", UPI.reference)])
        self.assertEqual(self.sell(self.cart(("BGR", 1)), [UPI]).invoice_no, receipt.invoice_no)
        self.assertEqual(self.payments.unresolved(), [])

    def test_recovery_never_voids_or_forgets_a_confirmed_payment(self) -> None:
        with mock.patch.object(TenderProcessor, "release"):  # As if the process died before the commit.
            with self.assertRaises(KeyboardInterrupt):
                self.sell(self.cart(("BGR", 1)), [UPI], before_commit_hook=mock.Mock(side_effect=KeyboardInterrupt))
        for _ in range(2):
            self.assertEqual(self.pos.sales.recover_incomplete_sales(), 0)
        [open_payment] = self.payments.unresolved()
        self.assertEqual((open_payment["approval_code"], open_payment["amount_paise"]), (UPI.reference, 12600))
        self.assertEqual(sum(e["action"] == "payment_held" for e in self.pos.audit.query()), 1)

        # The admin refunded the customer: the sale ends, and the reference can never pay another bill.
        self.payments.resolve(open_payment["id"], "admin1")
        with self.assertRaisesRegex(RuntimeError, "marked as refunded"):
            self.sell(self.cart(("BGR", 1)), [UPI])
        self.pos.sales.recover_incomplete_sales()
        self.assertEqual(self.rows("SELECT status FROM sales"), [("cancelled",)])
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.sell(self.cart(("BGR", 1)), [UPI])
        with self.assertRaisesRegex(ValueError, "already used"):
            self.sell(self.cart(("BGR", 1)), [UPI], "k2")

    def test_held_payment_moves_to_the_next_open_day(self) -> None:
        self.fail_commit([UPI])
        self.pos.shifts.close_shift(self.cashier)
        with tempfile.TemporaryDirectory() as folder:
            FiscalManager(self.db, self.pos.audit, self.config, Path(folder)).end_of_day(DAY)
        with self.assertRaises(ValueError):  # The day is closed.
            self.sell(self.cart(("BGR", 1)), [UPI])
        self.assertEqual(self.tenders()[0][2:], ("void_failed", UPI.reference))
        self.shift = self.pos.shifts.open_shift(self.cashier, "2027-01-02", 0)
        self.sell(self.cart(("BGR", 1)), [UPI])
        self.assertEqual(
            self.rows("SELECT business_date, shift_id, status FROM sales"),
            [("2027-01-02", self.shift.shift_id, "committed")],
        )

    def test_hyphens_do_not_make_a_used_upi_reference_new(self) -> None:
        self.sell(self.cart(("BGR", 1)), [UPI])
        for index, copy in enumerate(("5123-4567-8901", "512345678901-", "-512345678901")):
            with self.subTest(copy=copy), self.assertRaisesRegex(ValueError, "already used"):
                self.sell(self.cart(("BGR", 1)), [Tender("upi", 12600, copy)], f"copy{index}")
        halves = [Tender("upi", 6300, "600000000001"), Tender("upi", 6300, "6000-0000-0001")]
        with self.assertRaisesRegex(ValueError, "already used"):
            self.sell(self.cart(("BGR", 1)), halves, "halves")
        for empty in ("----", "--------"):
            with self.subTest(empty=empty), self.assertRaises(ValueError):
                self.sell(self.cart(("BGR", 1)), [Tender("card", 12600, empty)], "empty")

    def test_recovery_never_cancels_a_sale_that_another_process_just_saved(self) -> None:
        self.fail_commit([UPI])
        sales = self.pos.sales
        patched = mock.patch.object(sales._payments, "release")

        def commit_first(sale_id: str) -> None:
            patched.stop()
            self.sell(self.cart(("BGR", 1)), [UPI])
            sales._payments.release(sale_id)

        patched.start().side_effect = commit_first
        self.assertEqual(sales.recover_incomplete_sales(), 0)
        self.assertEqual(self.rows("SELECT status FROM sales"), [("committed",)])
        self.assertEqual(self.tenders()[0][2], "settled")

    def test_recovery_during_the_commit_can_be_repeated(self) -> None:
        with self.assertRaises(PaymentHeld):
            self.sell(self.cart(("BGR", 1)), [UPI], before_commit_hook=self.pos.sales.recover_incomplete_sales)
        self.assertTrue(self.sell(self.cart(("BGR", 1)), [UPI]).invoice_no)


class TestManualRefunds(ManualTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sale = self.sell(self.cart(("BGR", 2)), [UPI, Tender("card", 10000, "A1B2C3"), Tender("cash", 2600)])

    def start(self, quantity: int = 2, key: str = "r1"):
        return self.pos.returns.return_items(
            self.cashier, self.shift, self.sale.invoice_no, {"BGR": quantity}, "cold", key, self.boss
        )

    def test_credit_note_waits_for_every_refund_reference(self) -> None:
        note = self.start()
        self.assertEqual((note.credit_note_no, note.receipt_text), ("", ""))
        self.assertEqual(
            [(due.tender_type, due.amount_paise, due.paid_reference) for due in note.refunds_due],
            [("upi", 12600, UPI.reference), ("card", 10000, "A1B2C3")],
        )
        self.assertEqual(self.start().refunds_due, note.refunds_due)  # A repeated request changes nothing.
        self.assertEqual(self.pos.returns.finish_pending_returns(), (0, 1))  # Neither does a restart.
        self.assertEqual(self.pos.returns.pending_returns()[0]["refunds_due"], note.refunds_due)
        with self.assertRaisesRegex(ValueError, "waits for its refund"):
            self.pos.shifts.close_shift(self.cashier)

        upi, card = (due.refund_id for due in note.refunds_due)
        for wrong in ({}, {upi: "R111"}, {upi: "R111", card: ""}, {upi: "R111", card: "R222", "x": "R333"}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                self.pos.returns.confirm_refunds(self.cashier, note.return_id, wrong)
        self.assertEqual(len(self.pos.returns.pending_returns()[0]["refunds_due"]), 2)

        done = self.pos.returns.confirm_refunds(self.cashier, note.return_id, {upi: "R111", card: "R222"})
        self.assertEqual((done.credit_note_no, done.cash_refund_paise), ("CN26-27/000001", 2600))
        self.assertIn("UPI R111:", done.receipt_text)
        again = self.pos.returns.confirm_refunds(self.cashier, note.return_id, {upi: "R111", card: "R222"})
        self.assertEqual(again.credit_note_no, done.credit_note_no)
        self.assertEqual(self.pos.returns.pending_returns(), [])
        self.assertEqual(self.pos.shifts.close_shift(self.cashier).expected_cash_paise, 0)

    def test_waiting_return_can_be_cancelled_with_approval(self) -> None:
        note = self.start(1)
        with self.assertRaises(SecurityError):
            self.pos.returns.cancel_return(self.cashier, note.return_id)
        self.pos.returns.cancel_return(self.cashier, note.return_id, self.boss)
        self.assertEqual(self.rows("SELECT * FROM sale_returns") + self.rows("SELECT * FROM return_tenders"), [])
        done = self.start(1, "r2")
        self.pos.returns.confirm_refunds(self.cashier, done.return_id, {done.refunds_due[0].refund_id: "R111"})
        with self.assertRaisesRegex(RuntimeError, "no longer"):
            self.pos.returns.cancel_return(self.boss, done.return_id)

    def test_payment_from_an_earlier_terminal_is_refunded_by_hand(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE sale_tenders SET manual = 0")
        note = self.start()
        self.assertEqual(len(note.refunds_due), 2)
        done = {due.refund_id: "REF1" for due in note.refunds_due}
        self.assertTrue(self.pos.returns.confirm_refunds(self.cashier, note.return_id, done).credit_note_no)

    def test_cash_is_refunded_at_once(self) -> None:
        sale = self.sell(self.cart(("BGR", 1)), [Tender("cash", 12600)], "k2")
        note = self.pos.returns.void_sale(self.boss, self.shift, sale.invoice_no, "x", "v1")
        self.assertEqual((note.credit_note_no, note.refunds_due), ("CN26-27/000001", ()))

    def test_admin_can_resolve_a_refund_and_restart_finishes_it(self) -> None:
        self.start(1)
        [row] = self.payments.unresolved()
        self.payments.resolve(row["id"], "admin1")
        self.assertEqual(self.pos.returns.finish_pending_returns(), (1, 0))


class TestManualConsole(ManualTestCase):
    def test_pay_return_and_finish(self) -> None:
        console = RegisterConsole(self.pos, read_password=lambda _: "synth-pass", stdin=io.StringIO(), stdout=io.StringIO())

        def run(line: str, answers: str = "") -> str:
            console.stdin, console.stdout = io.StringIO(answers), io.StringIO()
            console.onecmd(line)
            return console.stdout.getvalue()

        run("login cash1")
        run("add BGR")
        self.assertIn("Enter the payment reference", run("pay upi 12600", "\n"))
        out = run("pay upi 12600", "512345678901\n")
        self.assertIn("█", out)
        self.assertIn("INR 126.00 to test.shop@example", out)
        self.assertIn("FY26-27/000001", out)
        out = run('return FY26-27/000001 "cold" BGR=1 boss1', "\n")
        self.assertIn("paid with 512345678901", out)
        self.assertIn("Use finish-returns", out)
        self.assertIn("cancelled", run("cancel-return FY26-27/000001 boss1"))
        run('return FY26-27/000001 "cold" BGR=1 boss1', "\n")
        self.assertIn("CN26-27/000001", run("finish-returns", "R111\n"))


class TestManualWeb(WebTestCase):
    def start(self, **kwargs) -> None:
        self.pos.localization.configure("IN", STORE)
        self.pos = build_services(self.db, self.config, SECRET)
        super().start(**kwargs)

    def test_qr_sale_and_refund(self) -> None:
        me = self.request("GET", "/api/me", token=self.cash_token)[1]
        self.assertEqual((me["payment_mode"], me["payments_simulated"]), ("manual", False))
        asked = {"amount_paise": 14700, "idempotency_key": "ab" * 16, "upi_id": "thief@example"}
        status, qr = self.request("POST", "/api/payments/upi-qr", asked, self.cash_token)
        self.assertEqual((status, qr["upi_id"]), (200, "test.shop@example"))
        self.assertEqual(
            qr["rows"], encode_qr(build_upi_qr_uri("test.shop@example", "Test Foods", 14700, "AB" * 16))
        )
        self.assertEqual(self.request("POST", "/api/payments/upi-qr", {**asked, "amount_paise": 0}, self.cash_token)[0], 400)

        paid = [{"type": "upi", "amount_paise": 14700, "reference": "512345678901"}]
        with mock.patch("meridian_pos.runtime.register.enqueue_batch", side_effect=RuntimeError("full")):
            status, body = self.sale(tenders=paid)
        self.assertEqual((status, body["payment_held"]), (409, True))
        self.assertEqual(self.sale(tenders=[{**paid[0], "reference": "x"}], key="w2")[0], 400)
        status, sale = self.sale(tenders=paid)
        self.assertEqual(status, 200)

        refund = {
            "invoice_no": sale["invoice_no"], "reason": "x", "idempotency_key": "r1",
            "approver": {"username": "boss1", "password": "synth-pass"},
        }
        status, note = self.request("POST", "/api/voids", refund, self.cash_token)
        self.assertEqual((status, note["credit_note_no"]), (200, ""))
        [waiting] = self.request("GET", "/api/returns/pending", token=self.cash_token)[1]["returns"]
        self.assertEqual(waiting["refunds_due"], note["refunds_due"])
        cancel = {"return_id": note["return_id"]}
        self.assertEqual(self.request("POST", "/api/returns/cancel", cancel, self.cash_token)[0], 403)
        confirm = {**cancel, "references": {note["refunds_due"][0]["refund_id"]: "R111"}}
        status, note = self.request("POST", "/api/returns/confirm", confirm, self.cash_token)
        self.assertEqual((status, note["credit_note_no"]), (200, "CN26-27/000001"))
        self.assertEqual(self.request("GET", "/api/returns/pending", token=self.cash_token)[1], {"returns": []})


class TestQrCode(unittest.TestCase):
    def test_size_and_fixed_patterns(self) -> None:
        for length, size in ((14, 21), (15, 25), (152, 49), (213, 57), (666, 97)):
            rows = encode_qr("x" * length)
            self.assertEqual((len(rows), {len(row) for row in rows}), (size, {size}))
            for corner in (rows[0][:8], rows[0][:-9:-1], rows[-1][:8]):
                self.assertEqual(corner, "11111110")
        with self.assertRaises(ValueError):
            encode_qr("x" * 667)
        self.assertEqual(len(qr_as_text(encode_qr("x")).splitlines()), 15)

    def test_uri_has_no_plus_for_a_space(self) -> None:
        self.assertIn("pn=Test%20Foods", build_upi_qr_uri("a@b", "Test Foods", 100, "R1"))


if __name__ == "__main__":
    unittest.main()

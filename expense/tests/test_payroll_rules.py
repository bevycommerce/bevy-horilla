"""
Payroll rules: original currencies kept, one open run at a time, email
identity checks, the claim-by-claim Google Sheet sync (against a fake Sheet),
a three-period replay, and the possible-duplicate hint.
"""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import unquote

from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from expense import payroll, sheets
from expense.models import Expense, ExpenseProof, ExpenseReview, PayoutRun
from expense.tests.test_payroll import TODAY, PayrollBase, make_employee
from horilla.testkit import make_company, make_user
from notifications.models import Notification


class FakeSheet(sheets.SheetClient):
    """Keeps the cells as the Google Sheet would, behind the same requests."""

    def __init__(self):
        self.fail = False
        self.tabs = {}  # title -> {(row, column): value}
        self.row_count = {}

    @property
    def grid(self):
        return self.tabs[sheets.TAB]

    def _props(self, title):
        return {
            "sheetId": list(self.tabs).index(title),
            "title": title,
            "gridProperties": {"rowCount": self.row_count[title]},
        }

    def _call(self, method, path, json=None, **kwargs):
        if self.fail:
            raise sheets.SheetSyncError("Google refused access.")
        if path.startswith("?fields"):
            return {"sheets": [{"properties": self._props(t)} for t in self.tabs]}
        if path.startswith("/values/"):
            title, cells = unquote(path[len("/values/") :]).split("!")
            grid = self.tabs[title.strip("'")]
            first = 0 if cells == "A:A" else sheets.SUMMARY_FIRST_ROW - 1
            width = 1 if cells == "A:A" else 3
            last = max((r for r, c in grid if c == 0), default=-1)
            return {
                "values": [
                    [self._shown(grid, r, c) for c in range(width) if (r, c) in grid]
                    for r in range(first, last + 1)
                ]
            }
        for request in json["requests"]:
            if "addSheet" in request:
                title = request["addSheet"]["properties"]["title"]
                self.tabs[title], self.row_count[title] = {}, 1000
                return {"replies": [{"addSheet": {"properties": self._props(title)}}]}
            if "appendDimension" in request:
                title = list(self.tabs)[request["appendDimension"]["sheetId"]]
                self.row_count[title] += request["appendDimension"]["length"]
                continue
            cells = request["updateCells"]
            title = list(self.tabs)[cells.get("start", cells.get("range"))["sheetId"]]
            if "range" in cells:
                self.tabs[title].clear()
                continue
            for offset, line in enumerate(cells["rows"]):
                row = cells["start"]["rowIndex"] + offset
                assert row < self.row_count[title], "Google refuses rows outside"
                for column, cell in enumerate(line["values"]):
                    self.tabs[title].pop((row, column), None)
                    for value in cell.get("userEnteredValue", {}).values():
                        self.tabs[title][row, column] = value
        return {}

    def _shown(self, grid, row, column):
        """
        What Google would show: the summary's formulas as if every rate were
        1, so each person is Ready with the sum of their unpaid claims.
        Tests set a cell to a plain value to show something else.
        """
        value = grid[row, column]
        if not str(value).startswith("="):
            return value
        if column == 2:
            return sheets.READY
        email = grid[row, 0]
        return sum(
            r["Amount"]
            for r in self.rows().values()
            if r["Company Email"] == email and r["Status"] == sheets.APPROVED
        )

    def summary(self):
        """Email -> (Expense CAD cell, Check cell) of the summary tab."""
        grid = self.tabs[sheets.SUMMARY_TAB]
        return {
            value: (grid.get((r, 1)), grid.get((r, 2)))
            for (r, c), value in grid.items()
            if c == 0 and r >= sheets.SUMMARY_FIRST_ROW - 1
        }

    def rows(self):
        """Claim ID -> {heading: value}, checking no claim is there twice."""
        found = {}
        for r in range(1, max((r for r, _c in self.grid), default=0) + 1):
            row = {h: self.grid.get((r, c)) for c, h in enumerate(sheets.HEADERS)}
            assert row["Claim ID"] not in found, "duplicate claim row"
            found[row["Claim ID"]] = row
        return found

    def to_pay(self):
        """What the Sheet's totals count: unpaid, per email and currency."""
        totals = {}
        for row in self.rows().values():
            if row["Status"] == sheets.APPROVED:
                key = (row["Company Email"], row["Currency"])
                totals[key] = totals.get(key, 0) + row["Amount"]
        return totals


class SheetBase(PayrollBase):
    def setUp(self):
        super().setUp()
        self.sheet = FakeSheet()
        for target, value in (
            ("expense.sheets.SheetClient", mock.Mock(return_value=self.sheet)),
            ("expense.sheets.is_configured", mock.Mock(return_value=True)),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sync(self, run):
        return self.client.post(
            reverse("expense-payroll-sync", args=[run.pk]), follow=True
        )

    def cancel(self, run):
        return self.client.post(
            reverse("expense-payroll-cancel", args=[run.pk]),
            {"reason": "x", "confirm": "1"},
            follow=True,
        )


class SheetSyncTests(SheetBase):
    def test_mixed_currencies_keep_their_amount_and_currency(self):
        self.expense(self.alice, "1200.50")
        self.expense(self.alice, 20, currency="USD")
        self.expense(self.alice, 30, currency="CAD")
        self.expense(self.bob, 900, currency="PKR")
        self.create_run()
        self.assertEqual(
            self.sheet.to_pay(),
            {
                ("pay-alice@test.horilla", "BDT"): 1200.5,
                ("pay-alice@test.horilla", "USD"): 20,
                ("pay-alice@test.horilla", "CAD"): 30,
                ("pay-bob@test.horilla", "PKR"): 900,
            },
        )

    def test_dates_are_real_sheet_dates_and_text_stays_text(self):
        expense = self.expense(self.alice, 100, vendor="=IMPORTXML(1)")
        self.create_run()
        row = self.sheet.rows()[expense.claim_id]
        days = (TODAY - type(TODAY)(1899, 12, 30)).days
        self.assertEqual((row["Expense Date"], row["Approved On"]), (days, days))
        self.assertEqual(
            sheets._cell(expense.vendor),
            {"userEnteredValue": {"stringValue": "=IMPORTXML(1)"}},
        )

    def test_repeated_syncs_update_the_same_rows(self):
        expense = self.expense(self.alice, 100)
        self.expense(self.bob, 70)
        run = self.create_run()
        # HR's own column beside ours is left alone.
        self.sheet.grid[1, 15] = "HR note"
        before = deepcopy(self.sheet.tabs)
        self.sync(run)
        self.sync(run)
        self.assertEqual(self.sheet.tabs, before)
        self.assertEqual(len(self.sheet.rows()), 2)
        self.assertIn(expense.claim_id, self.sheet.rows())

    def test_paid_claims_stay_as_history_and_leave_the_next_payout(self):
        first = self.expense(self.alice, 100)
        run = self.create_run()
        self.assertEqual(
            self.sheet.rows()[first.claim_id]["Status"], "Approved"
        )  # exported is not paid
        self.mark_paid(run)
        row = self.sheet.rows()[first.claim_id]
        self.assertEqual((row["Status"], row["Payout ID"]), ("Paid", run.code))
        self.assertIsNotNone(row["Paid On"])
        self.assertEqual(self.sheet.to_pay(), {})

        self.expense(self.alice, 60)
        self.create_run()
        self.assertEqual(self.sheet.to_pay(), {("pay-alice@test.horilla", "BDT"): 60})
        self.assertEqual(self.sheet.rows()[first.claim_id]["Status"], "Paid")

    def test_claims_approved_later_can_join_the_open_run(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        late = self.expense(self.bob, 70, TODAY - timedelta(days=90))
        self.assertNotIn(late.claim_id, self.sheet.rows())
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertContains(page, "1 more expense approved")
        url = reverse("expense-payroll-add", args=[run.pk])
        self.client.post(url, {"preview_key": "old"})
        self.assertEqual(run.items.count(), 1)
        self.client.post(url, {"preview_key": page.context["preview_key"]})
        self.assertEqual(run.items.count(), 2)
        self.assertEqual(self.sheet.rows()[late.claim_id]["Amount"], 70)
        self.mark_paid(run)
        self.expense(self.bob, 5)
        self.client.post(url, {"preview_key": page.context["preview_key"]})
        self.assertEqual(run.items.count(), 2)

    def test_cancelled_run_is_withdrawn_then_reused_in_the_same_row(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        self.client.post(
            reverse("expense-payroll-cancel", args=[run.pk]), {"reason": "x"}
        )
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)  # needs confirmation
        self.cancel(run)
        self.assertEqual(self.sheet.rows()[expense.claim_id]["Status"], "Withdrawn")
        second = self.create_run()
        row = self.sheet.rows()[expense.claim_id]
        self.assertEqual((row["Status"], row["Payout ID"]), ("Approved", second.code))

    def test_failed_sync_keeps_the_run_and_can_be_retried(self):
        self.sheet.fail = True
        self.expense(self.alice, 100)
        run = self.create_run()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        # Recorded as sent even though it failed: a cancel will ask to confirm.
        self.assertTrue(run.handed_off)
        self.assertIn("refused", run.sheet_error)
        self.assertContains(self.last_response, "Could not update the expense")
        self.sheet.fail = False
        self.sync(run)
        run.refresh_from_db()
        self.assertEqual(run.sheet_error, "")
        self.assertEqual(len(self.sheet.rows()), 1)

    def test_failed_cancellation_can_be_retried(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        self.sheet.fail = True
        response = self.cancel(run)
        self.assertContains(response, "Last update failed")
        self.assertContains(response, "Update sheet again")
        self.sheet.fail = False
        self.sync(run)
        self.assertEqual(self.sheet.rows()[expense.claim_id]["Status"], "Withdrawn")

    def test_a_crash_after_publishing_still_counts_as_handed_off(self):
        self.expense(self.alice, 100)

        class Crash(BaseException):
            pass

        with mock.patch("expense.sheets.write_claims", side_effect=Crash):
            with self.assertRaises(Crash):
                self.create_run()
        run = PayoutRun.objects.get()
        self.assertTrue(run.handed_off)
        self.assertIn("did not finish", run.sheet_error)

    def test_email_shared_after_the_run_is_marked_not_counted(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        type(self.bob.employee_work_info).objects.entire().filter(
            employee_id=self.bob
        ).update(email="pay-alice@test.horilla")
        self.assertContains(self.sync(run), "share an email")
        self.assertEqual(self.sheet.rows()[expense.claim_id]["Status"], "Check email")
        self.assertEqual(
            self.sheet.summary()["pay-alice@test.horilla"],
            ("CHECK EMAIL", "CHECK EMAIL"),
        )
        self.assertEqual(self.sheet.to_pay(), {})

    def test_tab_grows_past_its_last_row(self):
        self.sheet.tabs[sheets.TAB] = {}
        self.sheet.row_count[sheets.TAB] = 2
        for amount in (1, 2, 3):
            self.expense(self.alice, amount)
        self.create_run()
        self.assertEqual(len(self.sheet.rows()), 3)

    def test_summary_matches_hr_sample_and_lists_every_employee(self):
        make_employee(company=make_company("Other Co"), email="far@test.horilla")
        left = make_employee(company=self.company, email="left@test.horilla")
        self.expense(self.alice, 100)
        run = self.create_run()
        grid = self.sheet.tabs[sheets.SUMMARY_TAB]
        self.assertEqual(
            [grid[3, 0], grid[3, 2], grid[4, 0], grid[4, 2], grid[4, 3]],
            ["Period from", "Period to", "Payment date", "Include late unpaid", "Yes"],
        )
        self.assertEqual(
            [grid[7, c] for c in range(3)], ["Employee email", "Expense CAD", "Check"]
        )
        self.assertLessEqual(
            {"pay-alice@test.horilla", "far@test.horilla", "left@test.horilla"},
            set(self.sheet.summary()),
        )
        type(left).objects.entire().filter(pk=left.pk).update(is_active=False)
        self.sync(run)
        self.assertNotIn("left@test.horilla", self.sheet.summary())

    def show(self, email, total, check):
        """Make the Sheet's summary show ``total`` and ``check`` for ``email``."""
        grid = self.sheet.tabs[sheets.SUMMARY_TAB]
        for (r, c), value in list(grid.items()):
            if c == 0 and value == email:
                grid[r, 1], grid[r, 2] = total, check

    def test_cad_shown_on_the_sheet_is_kept_when_marked_paid(self):
        self.expense(self.alice, 100)
        self.expense(self.bob, 5)
        run = self.create_run()
        self.show("pay-alice@test.horilla", 46, "Ready")
        self.show("pay-bob@test.horilla", 3.5, "Ready")
        self.mark_paid(run, without_cad="")
        run.refresh_from_db()
        self.assertEqual(
            run.cad_paid,
            {"pay-alice@test.horilla": "46.00", "pay-bob@test.horilla": "3.50"},
        )
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertContains(page, "46.00")
        self.assertEqual(page.context["cad_total"], Decimal("49.50"))

    def test_check_rate_or_check_email_holds_mark_paid(self):
        expense = self.expense(self.alice, 100)
        self.expense(self.bob, 5, currency="USD")
        run = self.create_run()
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertEqual(page.context["checks"]["problems"], [])
        for check in ("CHECK RATE", "CHECK EMAIL"):
            self.show("pay-bob@test.horilla", check, check)
            page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
            self.assertContains(page, f"{check} for Test Employee")
            self.mark_paid(run)
            run.refresh_from_db()
            expense.refresh_from_db()
            self.assertEqual((run.status, expense.status), ("prepared", "approved"))
            self.assertFalse(Notification.objects.exists())
        self.show("pay-bob@test.horilla", 7, "Ready")
        self.mark_paid(run, without_cad="")
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PAID)

    def test_someone_missing_from_the_summary_holds_mark_paid(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        grid = self.sheet.tabs[sheets.SUMMARY_TAB]
        row = next(r for (r, c), v in grid.items() if v == "pay-alice@test.horilla")
        for key in [k for k in grid if k[0] == row]:
            del grid[key]
        self.mark_paid(run)
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)

    def test_unreadable_sheet_asks_before_closing_without_cad(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.sheet.fail = True
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertContains(page, 'name="without_cad"')
        self.mark_paid(run, without_cad="")
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        self.mark_paid(run)
        run.refresh_from_db()
        self.assertEqual((run.status, run.cad_paid), (PayoutRun.PAID, {}))

    def test_a_failed_last_sync_counts_as_unreadable(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        PayoutRun.objects.filter(pk=run.pk).update(sheet_error="Google refused")
        self.mark_paid(run, without_cad="")
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)

    def test_an_older_sync_keeps_a_newer_unfinished_marker(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        original = payroll.sheet_rows

        def newer_change_meanwhile():
            rows = original()
            # Another sync marks the run after this one has read the claims.
            PayoutRun.objects.filter(pk=run.pk).update(
                sheet_synced_at=timezone.now() + timedelta(seconds=5),
                sheet_error="The last update did not finish. Try again.",
            )
            return rows

        with mock.patch.object(payroll, "sheet_rows", newer_change_meanwhile):
            self.sync(run)
        run.refresh_from_db()
        self.assertTrue(run.sheet_error)

    def test_a_damaged_tab_is_reported_not_guessed(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.sheet.grid[5, 0] = self.sheet.grid[1, 0]
        self.assertContains(self.sync(run), "twice")
        del self.sheet.grid[5, 0]
        self.sheet.grid[0, 0] = "something else"
        self.assertContains(self.sync(run), "headings")


class HoldForLaterTests(SheetBase):
    def hold(self, run, employee):
        return self.client.post(
            reverse("expense-payroll-hold", args=[run.pk]),
            {"employee": employee.pk},
            follow=True,
        )

    def test_someone_paid_on_another_date_waits_for_a_later_run(self):
        alices = self.expense(self.alice, 100)
        bobs = self.expense(self.bob, 70)
        run = self.create_run()
        page = self.hold(run, self.bob)
        self.assertContains(page, "out of this run")
        self.assertEqual(page.context["held"], ["Test Employee"])
        # The run counts only what it still pays.
        self.assertEqual(page.context["employee_count"], 1)
        self.assertEqual(page.context["totals"], [("BDT", 100)])
        # Not offered back to this run; the Sheet stops counting it.
        self.assertEqual(page.context["new_expenses"], [])
        self.assertEqual(self.sheet.rows()[bobs.claim_id]["Status"], "Withdrawn")
        self.mark_paid(run)
        alices.refresh_from_db()
        bobs.refresh_from_db()
        self.assertEqual((alices.status, bobs.status), ("paid", "approved"))
        overview = self.client.get(reverse("people-ops")).context["hr"]
        self.assertEqual(overview["paid_this_month"], [("BDT", 100)])
        later = self.create_run()
        self.assertEqual(list(later.items.values_list("expense", flat=True)), [bobs.pk])
        self.assertEqual(self.sheet.rows()[bobs.claim_id]["Status"], "Approved")
        self.assertEqual(len(self.sheet.rows()), 2)

    def test_only_paid_claims_get_a_paid_on_date(self):
        paid = self.expense(self.alice, 100)
        held = self.expense(self.bob, 70)
        undone = self.expense(self.alice, 30)
        run = self.create_run()
        self.hold(run, self.bob)
        self.client.post(
            reverse("expense-decide", args=[undone.pk]),
            {"decision": "undo", "note": "x", "revision": undone.current_revision()},
        )
        self.mark_paid(run, without_cad="")
        rows = self.sheet.rows()
        days = (TODAY - type(TODAY)(1899, 12, 30)).days
        self.assertEqual(
            {k: (v["Status"], v["Paid On"]) for k, v in rows.items()},
            {
                paid.claim_id: ("Paid", days),
                held.claim_id: ("Withdrawn", None),
                undone.claim_id: ("Withdrawn", None),
            },
        )
        held.refresh_from_db()
        undone.refresh_from_db()
        self.assertEqual((held.status, undone.status), ("approved", "submitted"))
        # The download says the same.
        rows = payroll.sheet_rows()[0]
        self.assertEqual(
            sorted((r[0], r[10], r[13]) for r in rows),
            sorted(
                [
                    (paid.claim_id, "Paid", TODAY),
                    (held.claim_id, "Withdrawn", None),
                    (undone.claim_id, "Withdrawn", None),
                ]
            ),
        )

    def test_a_downloaded_run_asks_before_holding(self):
        self.expense(self.alice, 100)
        self.expense(self.bob, 70)
        run = self.create_run()
        self.client.get(reverse("expense-payroll-export", args=[run.pk, "csv"]))
        page = self.hold(run, self.bob)
        self.assertContains(page, "Confirm payroll will not pay")
        self.assertEqual(run.items.filter(active=True).count(), 2)
        page = self.client.post(
            reverse("expense-payroll-hold", args=[run.pk]),
            {"employee": self.bob.pk, "confirm": "1"},
            follow=True,
        )
        self.assertEqual(run.items.filter(active=True).count(), 1)
        # Still said, though the Sheet was updated: the file can't be.
        self.assertContains(page, "Tell payroll not to pay these from that file")
        home = self.client.get(reverse("expense-payroll"))
        self.assertEqual(home.context["runs"][0].expense_count, 1)

    def test_a_changed_work_email_is_not_split_within_a_run(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        type(self.alice.employee_work_info).objects.entire().filter(
            employee_id=self.alice
        ).update(email="alice.new@test.horilla")
        self.expense(self.alice, 30)
        self.expense(self.bob, 70)
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        response = self.client.post(
            reverse("expense-payroll-add", args=[run.pk]),
            {"preview_key": page.context["preview_key"]},
            follow=True,
        )
        self.assertContains(response, "changed after this run was prepared")
        self.assertEqual(run.items.filter(active=True).count(), 1)

    def test_a_run_with_nobody_left_cannot_be_marked_paid(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.hold(run, self.alice)
        self.mark_paid(run)
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)

    def test_only_an_open_run_can_hold(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.mark_paid(run)
        self.hold(run, self.alice)
        self.assertEqual(run.items.filter(active=True).count(), 1)


class UndoApprovalTests(SheetBase):
    def undo(self, expense, note="Approved the wrong one"):
        return self.client.post(
            reverse("expense-decide", args=[expense.pk]),
            {"decision": "undo", "note": note, "revision": expense.current_revision()},
            follow=True,
        )

    def test_mistaken_approval_goes_back_to_review_and_leaves_the_run(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        page = self.client.get(reverse("expense-detail", args=[expense.pk]))
        self.assertContains(page, "Undo approval")
        self.assertContains(self.undo(expense, note=""), "Write why")
        page = self.undo(expense)
        self.assertContains(page, run.code)
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.assertEqual(expense.reviews.last().action, ExpenseReview.UNAPPROVED)
        self.assertEqual(expense.reviews.last().note, "Approved the wrong one")
        self.assertFalse(run.items.filter(active=True).exists())
        self.assertEqual(self.sheet.rows()[expense.claim_id]["Status"], "Withdrawn")
        self.assertTrue(Notification.objects.filter(recipient=self.alice_user).exists())

    def test_undo_warns_about_a_downloaded_file_even_when_the_sheet_is_updated(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        self.client.get(reverse("expense-payroll-export", args=[run.pk, "csv"]))
        page = self.undo(expense)
        self.assertEqual(self.sheet.rows()[expense.claim_id]["Status"], "Withdrawn")
        self.assertContains(page, "That run was downloaded")

    def approve(self, expense):
        expense.refresh_from_db()
        return self.client.post(
            reverse("expense-decide", args=[expense.pk]),
            {"decision": "approve", "revision": expense.current_revision()},
            follow=True,
        )

    def test_undone_then_approved_again_is_offered_back_to_the_open_run(self):
        # EXP-0016 on staging: undone, approved again, then silently left out.
        kept = self.expense(self.alice, 100)
        again = self.expense(self.alice, 30)
        run = self.create_run()
        self.undo(again)
        page = self.approve(again)
        self.assertContains(page, f"Payroll run {run.code} is open")
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertEqual(page.context["new_expenses"], [again])
        self.assertEqual(page.context["held"], [])
        self.client.post(
            reverse("expense-payroll-add", args=[run.pk]),
            {"preview_key": page.context["preview_key"]},
        )
        self.assertEqual(
            set(run.items.filter(active=True).values_list("expense", flat=True)),
            {kept.pk, again.pk},
        )
        self.assertEqual(self.sheet.rows()[again.claim_id]["Status"], "Approved")
        self.mark_paid(run, without_cad="")
        again.refresh_from_db()
        self.assertEqual(again.status, Expense.PAID)

    def test_a_hold_after_adding_it_back_is_kept(self):
        self.expense(self.alice, 100)
        bobs = self.expense(self.bob, 30)
        run = self.create_run()
        self.undo(bobs)
        self.approve(bobs)
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.client.post(
            reverse("expense-payroll-add", args=[run.pk]),
            {"preview_key": page.context["preview_key"]},
        )
        self.assertTrue(run.items.filter(expense=bobs, active=True).exists())
        self.client.post(
            reverse("expense-payroll-hold", args=[run.pk]), {"employee": self.bob.pk}
        )
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertEqual(page.context["new_expenses"], [])
        self.assertEqual(page.context["held"], ["Test Employee"])
        # Undone and approved again after the hold: offered again.
        self.undo(bobs)
        self.approve(bobs)
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertEqual(page.context["new_expenses"], [bobs])
        self.assertEqual(page.context["held"], [])

    def test_mark_paid_is_refused_while_an_approved_claim_is_left_out(self):
        self.expense(self.alice, 100)
        later = self.expense(self.alice, 30)
        run = self.create_run()
        self.undo(later)
        self.approve(later)
        response = self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat()},
            follow=True,
        )
        self.assertContains(response, later.claim_id)
        self.assertContains(response, 'name="left_out"')
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        # Confirmed on purpose: it waits for the next run, unpaid.
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "left_out": "1"},
        )
        run.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual((run.status, later.status), (PayoutRun.PAID, Expense.APPROVED))
        self.assertEqual(self.create_run().items.get().expense, later)

    def test_waiting_approval_is_undone_too(self):
        expense = self.expense(self.alice, 100)
        self.undo(expense)
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)

    def test_a_paid_expense_keeps_its_approval(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        self.mark_paid(run)
        self.assertContains(self.undo(expense), "already paid")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.PAID)
        page = self.client.get(reverse("expense-detail", args=[expense.pk]))
        self.assertNotContains(page, "Undo approval")

    def test_nobody_undoes_their_own_approval(self):
        user = make_user("pay-hr2")
        hr = make_employee(
            company=self.company, email="pay-hr2@test.horilla", user=user
        )
        user.user_permissions.add(*self.hr_user.user_permissions.all())
        expense = self.expense(hr, 100)
        self.client.force_login(user)
        self.undo(expense)
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.APPROVED)


class CurrencyMissingTests(PayrollBase):
    def test_approved_without_currency_waits_until_the_employee_adds_it(self):
        expense = self.expense(self.alice, 100, currency="")
        ExpenseProof.objects.create(
            expense=expense, file="expense/proofs/x.pdf", original_name="x.pdf"
        )
        home = self.client.get(reverse("expense-payroll"))
        self.assertEqual(home.context["no_currency"], [expense])
        self.assertIsNone(self.create_run())
        decide = reverse("expense-decide", args=[expense.pk])
        data = {"revision": expense.current_revision(), "note": "Add the currency"}
        self.client.post(decide, {**data, "decision": "reject"})
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.REJECTED)

    def test_submitted_without_currency_cannot_be_approved(self):
        expense = self.expense(self.alice, 100, status=Expense.SUBMITTED, currency="")
        self.client.post(
            reverse("expense-decide", args=[expense.pk]),
            {"decision": "approve", "revision": 0},
        )
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)


class DraftPrivacyTests(PayrollBase):
    def open_bill(self, user, proof):
        self.client.force_login(user)
        return self.client.get(proof.file.url).status_code

    def test_hr_cannot_open_a_drafts_bill_or_see_it_as_a_duplicate(self):
        draft = self.expense(self.alice, 100, status=Expense.DRAFT)
        proof = ExpenseProof(expense=draft, original_name="bill.pdf")
        proof.file.save("bill.pdf", ContentFile(b"%PDF-1"), save=True)
        self.addCleanup(proof.file.delete, save=False)
        self.assertEqual(self.open_bill(self.alice_user, proof), 200)
        self.assertEqual(self.open_bill(self.hr_user, proof), 404)
        self.expense(self.alice, 100, status=Expense.SUBMITTED)
        queue = self.client.get(reverse("expense-review"))
        self.assertFalse(queue.context["expenses"][0].possible_duplicate)
        Expense.objects.filter(pk=draft.pk).update(status=Expense.SUBMITTED)
        self.assertEqual(self.open_bill(self.hr_user, proof), 200)


class OneOpenRunTests(PayrollBase):
    def test_second_run_waits_for_the_first_to_close(self):
        self.expense(self.alice, 100)
        first = self.create_run()
        self.expense(self.bob, 70)
        self.assertEqual(self.create_run().pk, first.pk)
        self.assertContains(self.last_response, "still open")
        self.assertContains(self.preview(TODAY.replace(day=1), TODAY), "is still open")
        self.client.post(
            reverse("expense-payroll-paid", args=[first.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1", "left_out": "1"},
        )
        second = self.create_run()
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(second.items.get().expense.employee_id, self.bob)


class IdentityTests(PayrollBase):
    def test_personal_email_is_never_used(self):
        type(self.alice.employee_work_info).objects.entire().filter(
            employee_id=self.alice
        ).update(email=None)
        self.expense(self.alice, 100)
        page = self.preview(TODAY.replace(day=1), TODAY)
        self.assertEqual(page.context["missing_email"], ["Test Employee"])
        self.assertContains(page, "No work email")
        self.assertIsNone(self.create_run())

    def test_employee_without_email_blocks_the_run(self):
        self.alice.email = ""
        self.alice.save(update_fields=["email"])
        work = self.alice.employee_work_info
        work.email = ""
        work.save(update_fields=["email"])
        self.expense(self.alice, 100)
        preview = self.preview(TODAY.replace(day=1), TODAY)
        self.assertTrue(preview.context["missing_email"])
        self.assertIsNone(self.create_run())

    def test_shared_email_blocks_the_run(self):
        # Upper case and outer spaces still count as the same address.
        Work = type(self.bob.employee_work_info)
        Work.objects.filter(pk=self.bob.employee_work_info.pk).update(
            email=" PAY-ALICE@test.horilla "
        )
        Work.objects.filter(pk=self.alice.employee_work_info.pk).update(
            email="pay-alice@test.horilla"
        )
        self.expense(self.alice, 100)
        self.expense(self.bob, 70)
        preview = self.preview(TODAY.replace(day=1), TODAY)
        self.assertIn("pay-alice@test.horilla", preview.context["shared_email"])
        self.assertIsNone(self.create_run())


class NotConnectedTests(PayrollBase):
    def test_without_sheet_settings_runs_work_and_nothing_is_sent(self):
        with mock.patch("expense.sheets.SheetClient") as client:
            self.expense(self.alice, 100)
            run = self.create_run()
            client.assert_not_called()
        self.assertIsNone(run.sheet_synced_at)
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        self.assertContains(page, "Not connected yet")
        response = self.client.post(
            reverse("expense-payroll-sync", args=[run.pk]), follow=True
        )
        self.assertContains(response, "not connected yet")

    def test_sheet_id_accepts_a_full_link(self):
        link = "https://docs.google.com/spreadsheets/d/abc_DEF-123/edit#gid=0"
        with mock.patch.dict("os.environ", {"PAYROLL_EXPENSE_SHEET_ID": link}):
            self.assertEqual(sheets.sheet_id(), "abc_DEF-123")
        with mock.patch.dict(
            "os.environ",
            {
                "GOOGLE_SERVICE_ACCOUNT_JSON": "not json",
                "PAYROLL_EXPENSE_SHEET_ID": "x",
            },
        ):
            self.assertFalse(sheets.is_configured())


class ThreePeriodReplayTests(PayrollBase):
    """The runbook's replay: late approvals go to the next run, paid never repeats."""

    def test_three_periods(self):
        p1 = (TODAY - timedelta(days=60), TODAY - timedelta(days=31))
        p2 = (TODAY - timedelta(days=30), TODAY - timedelta(days=1))
        self.expense(self.alice, 100, p1[0] + timedelta(days=2))
        late = self.expense(
            self.bob, 40, p1[0] + timedelta(days=5), status=Expense.SUBMITTED
        )
        run1 = self.create_run(*p1)
        self.assertEqual(self.totals(run1), [("BDT", 100)])
        self.client.post(
            reverse("expense-payroll-paid", args=[run1.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1"},
        )

        # Bob's older expense is approved only now: it joins the next run.
        Expense.objects.filter(pk=late.pk).update(status=Expense.APPROVED)
        self.expense(self.alice, 60, p2[0] + timedelta(days=3))
        home = self.client.get(reverse("expense-payroll"))
        self.assertEqual(home.context["period_from"], p2[0].isoformat())
        run2 = self.create_run(*p2)
        self.assertEqual(self.totals(run2), [("BDT", 100)])
        self.assertIn(late.pk, run2.items.values_list("expense_id", flat=True))
        self.client.post(
            reverse("expense-payroll-paid", args=[run2.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1"},
        )

        self.expense(self.bob, 25, TODAY)
        run3 = self.create_run(TODAY, TODAY)
        self.assertEqual(self.totals(run3), [("BDT", 25)])
        paid_twice = Expense.objects.filter(payout_items__active=True).values("pk")
        self.assertEqual(
            paid_twice.count(), len(set(paid_twice.values_list("pk", flat=True)))
        )


class DuplicateHintTests(PayrollBase):
    def test_same_date_and_amount_is_flagged_for_hr(self):
        first = self.expense(self.alice, 100, status=Expense.SUBMITTED, vendor="Cafe")
        self.expense(self.alice, 100, status=Expense.SUBMITTED, vendor="Cafe again")
        self.expense(
            self.alice, 100, status=Expense.SUBMITTED, currency="USD", vendor="$"
        )
        self.expense(self.bob, 100, status=Expense.SUBMITTED)
        queue = self.client.get(reverse("expense-review"))
        flags = {
            e.vendor: e.possible_duplicate
            for e in queue.context["expenses"]
            if e.employee_id == self.alice
        }
        self.assertEqual(flags, {"Cafe": True, "Cafe again": True, "$": False})
        bob = [e for e in queue.context["expenses"] if e.employee_id == self.bob][0]
        self.assertFalse(bob.possible_duplicate)
        detail = self.client.get(reverse("expense-detail", args=[first.pk]))
        self.assertContains(detail, "Possible duplicate")
        # The employee does not see HR's hint.
        self.client.force_login(self.alice_user)
        self.assertNotContains(
            self.client.get(reverse("expense-detail", args=[first.pk])),
            "Possible duplicate",
        )


class RetiredRouteTests(PayrollBase):
    def test_prototype_links_land_on_real_pages(self):
        for old, new in (
            ("/hr/", "/people-ops/"),
            ("/hr/seed.mjs", "/people-ops/"),
            ("/expenses/", "/expense/log/"),
            ("/insurance/logic.js", "/people-ops/insurance/"),
        ):
            with self.subTest(old=old):
                response = self.client.get(old)
                self.assertRedirects(response, new, fetch_redirect_response=False)

    def test_no_prototype_file_is_served(self):
        self.client.logout()
        user = make_user("pay-anyone")
        make_employee(company=self.company, email="pay-anyone@test.horilla", user=user)
        self.client.force_login(user)
        response = self.client.get("/expenses/payroll.js")
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("javascript", response.get("Content-Type", ""))


class SheetClientErrorTests(PayrollBase):
    def client_with(self, status=200, raises=None):
        client = sheets.SheetClient.__new__(sheets.SheetClient)
        client.base = "https://sheets.example/x"
        response = mock.Mock(status_code=status, content=b"{}", text="{}")
        response.json.return_value = {}
        client.session = mock.Mock()
        client.session.request.side_effect = raises
        client.session.request.return_value = response
        return client

    def test_google_errors_become_clear_messages(self):
        with mock.patch.dict(
            "os.environ",
            {"GOOGLE_SERVICE_ACCOUNT_JSON": '{"client_email": "bot@x.iam"}'},
        ):
            for status, text in (
                (403, "Share the sheet with bot@x.iam"),
                (404, "not found"),
                (500, "returned an error"),
            ):
                with self.subTest(status=status), self.assertRaisesMessage(
                    sheets.SheetSyncError, text
                ):
                    self.client_with(status).tab(sheets.TAB)
        with self.assertRaisesMessage(sheets.SheetSyncError, "could not be reached"):
            self.client_with(raises=OSError("timeout")).tab(sheets.TAB)

    def test_missing_settings_refuse_to_connect(self):
        with mock.patch.dict(
            "os.environ",
            {"GOOGLE_SERVICE_ACCOUNT_JSON": "", "PAYROLL_EXPENSE_SHEET_ID": ""},
        ):
            with self.assertRaisesMessage(sheets.SheetSyncError, "not set up"):
                sheets.SheetClient()


class KeySourceTests(PayrollBase):
    def test_key_file_and_leave_key_fallback(self):
        import json
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"client_email": "payroll-bot@x.iam"}, handle)
        env = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": "",
            "PAYROLL_SHEET_KEY_FILE": "",
            "LEAVE_APPROVER_SHEET_KEY_FILE": handle.name,
            "PAYROLL_EXPENSE_SHEET_ID": "abc",
        }
        with mock.patch.dict("os.environ", env):
            self.assertEqual(sheets.service_account_email(), "payroll-bot@x.iam")
            self.assertTrue(sheets.is_configured())
        env["LEAVE_APPROVER_SHEET_KEY_FILE"] = "/nonexistent/key.json"
        with mock.patch.dict("os.environ", env):
            self.assertFalse(sheets.is_configured())


class ReviewFindingTests(PayrollBase):
    def test_database_refuses_a_second_open_run(self):
        fields = dict(period_start=TODAY, period_end=TODAY)
        PayoutRun.objects.create(**fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PayoutRun.objects.create(**fields)
        PayoutRun.objects.create(status=PayoutRun.PAID, **fields)

    def test_email_changed_after_preview_refreshes_it(self):
        self.expense(self.alice, 100)
        start = TODAY.replace(day=1)
        key = self.preview(start, TODAY).context["preview_key"]
        self.alice.employee_work_info.email = "new@test.horilla"
        self.alice.employee_work_info.save()
        self.client.post(
            reverse("expense-payroll-prepare"),
            {"from": start, "to": TODAY, "preview_key": key},
        )
        self.assertFalse(PayoutRun.objects.exists())

    def test_email_shared_with_someone_not_paid_blocks_the_run(self):
        self.expense(self.alice, 100)
        type(self.bob.employee_work_info).objects.entire().filter(
            employee_id=self.bob
        ).update(email="PAY-ALICE@test.horilla ")
        self.assertIsNone(self.create_run())

    def test_a_download_that_loses_to_a_cancel_hands_out_nothing(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        original = payroll._run_items

        def cancel_meanwhile(r):
            items = original(r)
            PayoutRun.objects.filter(pk=r.pk).update(status=PayoutRun.CANCELLED)
            return items

        with mock.patch("expense.payroll._run_items", cancel_meanwhile):
            response = self.client.get(
                reverse("expense-payroll-export", args=[run.pk, "csv"])
            )
        self.assertEqual(response.status_code, 302)

    def test_key_that_is_not_an_object_means_not_connected(self):
        with mock.patch.dict(
            "os.environ", {"GOOGLE_SERVICE_ACCOUNT_JSON": '["invalid"]'}
        ):
            self.assertIsNone(sheets._key_info())
            self.assertEqual(sheets.service_account_email(), "")

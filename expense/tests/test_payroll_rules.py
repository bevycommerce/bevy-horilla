"""
Payroll rules from the People Ops runbook: CAD rate fixed per run, one open
run at a time, email identity checks, the Google Sheet sync (with a fake
Sheets API), a three-period replay, and the possible-duplicate hint.
"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import IntegrityError, transaction
from django.urls import reverse

from expense import payroll, sheets
from expense.models import Expense, PayoutRun
from expense.tests.test_payroll import TODAY, PayrollBase
from horilla.testkit import make_company, make_employee, make_user


class FakeSheets:
    """Records what the sync writes, like the Sheets API would store it."""

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
        self.cells = {}
        self.existing_tabs = set()

    def tabs(self):
        return set(self.existing_tabs)

    def add_tabs(self, titles):
        self.existing_tabs.update(titles)

    def clear(self, cell_range):
        self.calls.append(("clear", cell_range))

    def write(self, cell_range, rows):
        if self.fail:
            raise sheets.SheetSyncError("Google refused access.")
        self.calls.append(("write", cell_range, rows))
        self.cells[cell_range] = rows

    def read(self, cell_range):
        tab = cell_range.split("!")[0]
        lines = sorted(
            (int(r.split("!A")[1].split(":")[0]), rows)
            for r, rows in self.cells.items()
            if r.startswith(tab) and "!A" in r and r.split("!A")[1][0].isdigit()
        )
        return [rows[0][:1] for _line, rows in lines]


class RateTests(PayrollBase):
    def test_rate_is_required_and_must_be_sane(self):
        self.expense(self.alice, 100)
        for rate in ("", "0", "-5", "abc", "1.23456", "NaN", "Infinity", "99999999"):
            with self.subTest(rate=rate):
                self.assertIsNone(self.create_run(rate=rate))

    def test_cad_is_fixed_per_employee_and_rounded_to_the_cent(self):
        self.expense(self.alice, 100)
        self.expense(self.alice, 33)
        self.expense(self.bob, 1)
        run = self.create_run(rate="88.5")
        self.assertEqual(run.cad_rate, Decimal("88.5000"))
        # 133 / 88.5 = 1.5028 -> 1.50 ; 1 / 88.5 = 0.0113 -> 0.01
        self.assertEqual(run.total_cad, Decimal("1.51"))
        people = self.client.get(reverse("expense-payroll-run", args=[run.pk])).context[
            "people"
        ]
        self.assertEqual(
            {p["employee_email"]: p["total_cad"] for p in people},
            {
                "pay-alice@test.horilla": Decimal("1.50"),
                "pay-bob@test.horilla": Decimal("0.01"),
            },
        )

    def test_rate_is_offered_again_next_time(self):
        self.expense(self.alice, 100, TODAY - timedelta(days=3))
        run = self.create_run(
            start=TODAY - timedelta(days=5), end=TODAY - timedelta(days=1), rate="87.25"
        )
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat()},
        )
        preview = self.preview(TODAY, TODAY)
        self.assertEqual(preview.context["rate"], Decimal("87.2500"))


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
            {"paid_on": TODAY.isoformat()},
        )
        second = self.create_run()
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(second.items.get().expense.employee_id, self.bob)


class IdentityTests(PayrollBase):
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


@mock.patch("expense.sheets.is_configured", return_value=True)
class SheetSyncTests(PayrollBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeSheets()
        patcher = mock.patch("expense.sheets.SheetClient", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tab_rows(self):
        """The rows of the latest write to the data block (row 9 onwards)."""
        return [
            c[2]
            for c in self.fake.calls
            if c[0] == "write" and c[1].startswith(f"'{sheets.TAB}'!A9")
        ][-1]

    def statuses(self):
        return [
            c[2][0][1]
            for c in self.fake.calls
            if c[0] == "write" and c[1].endswith("A2:B2")
        ]

    def test_creating_a_run_writes_the_sheet(self, _configured):
        self.expense(self.alice, 100)
        run = self.create_run(rate="50")
        run.refresh_from_db()
        self.assertIsNotNone(run.sheet_synced_at)
        self.assertEqual(run.sheet_error, "")
        rows = self.tab_rows()
        self.assertEqual(rows[0], sheets.HEADERS)
        by_email = {r[0]: r for r in rows[1:]}
        self.assertEqual(by_email["pay-alice@test.horilla"][3:], [100, 2.0, 1])
        # Everyone else active appears at zero, so a missing row means a problem.
        self.assertEqual(by_email["pay-bob@test.horilla"][3:], [0, 0.0, 0])
        self.assertEqual(self.statuses(), ["SYNCING", "COMPLETE"])
        header = self.fake.cells[f"'{sheets.TAB}'!A1:B8"]
        self.assertIn(["Run ID", run.code], header)

    def test_failed_sync_keeps_the_run_and_can_be_retried(self, _configured):
        self.fake.fail = True
        self.expense(self.alice, 100)
        run = self.create_run()
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        # Recorded as sent even though it failed: a cancel will ask to confirm.
        self.assertIsNotNone(run.sheet_synced_at)
        self.assertIn("refused", run.sheet_error)
        self.assertContains(
            self.last_response, "Could not update the payroll Google Sheet"
        )
        self.fake.fail = False
        self.client.post(reverse("expense-payroll-sync", args=[run.pk]))
        run.refresh_from_db()
        self.assertIsNotNone(run.sheet_synced_at)
        self.assertEqual(run.sheet_error, "")

    def test_cancel_after_sync_needs_confirmation_and_clears_the_sheet(
        self, _configured
    ):
        self.expense(self.alice, 100)
        run = self.create_run()
        url = reverse("expense-payroll-cancel", args=[run.pk])
        self.client.post(url, {"reason": "Wrong rate"})
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        self.client.post(url, {"reason": "Wrong rate", "confirm": "1"})
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.CANCELLED)
        self.assertEqual(self.tab_rows(), [sheets.HEADERS])
        self.assertEqual(self.statuses()[-1], "CANCELLED")

    def test_paid_run_keeps_its_amounts_and_history_is_upserted(self, _configured):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "reference": "B-1"},
        )
        by_email = {r[0]: r for r in self.tab_rows()[1:]}
        self.assertEqual(by_email["pay-alice@test.horilla"][3], 100)
        history = {
            k: v
            for k, v in self.fake.cells.items()
            if k.startswith(f"'{sheets.HISTORY_TAB}'!A2")
        }
        self.assertEqual(len(history), 1)  # same row rewritten, not appended twice
        self.assertEqual(list(history.values())[0][0][8], "PAID")

    def test_only_the_latest_run_owns_the_sheet(self, _configured):
        self.expense(self.alice, 100)
        first = self.create_run()
        self.client.post(
            reverse("expense-payroll-paid", args=[first.pk]),
            {"paid_on": TODAY.isoformat()},
        )
        self.expense(self.bob, 70)
        self.create_run()
        writes = len(self.fake.calls)
        response = self.client.post(
            reverse("expense-payroll-sync", args=[first.pk]), follow=True
        )
        self.assertContains(response, "Only the latest payroll run")
        self.assertEqual(len(self.fake.calls), writes)

    def test_spreadsheet_text_is_written_raw(self, _configured):
        self.alice.employee_first_name = "=IMPORTXML(1)"
        self.alice.save(update_fields=["employee_first_name"])
        self.expense(self.alice, 100)
        self.create_run()
        names = [r[1] for r in self.tab_rows()[1:]]
        self.assertTrue(any(n.startswith("=IMPORTXML") for n in names))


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
        self.assertEqual(run1.total_amount, 100)
        self.client.post(
            reverse("expense-payroll-paid", args=[run1.pk]),
            {"paid_on": TODAY.isoformat()},
        )

        # Bob's older expense is approved only now: it joins the next run.
        Expense.objects.filter(pk=late.pk).update(status=Expense.APPROVED)
        self.expense(self.alice, 60, p2[0] + timedelta(days=3))
        home = self.client.get(reverse("expense-payroll"))
        self.assertEqual(home.context["period_from"], p2[0].isoformat())
        run2 = self.create_run(*p2)
        self.assertEqual(run2.total_amount, 100)
        self.assertIn(late.pk, run2.items.values_list("expense_id", flat=True))
        self.client.post(
            reverse("expense-payroll-paid", args=[run2.pk]),
            {"paid_on": TODAY.isoformat()},
        )

        self.expense(self.bob, 25, TODAY)
        run3 = self.create_run(TODAY, TODAY)
        self.assertEqual(run3.total_amount, 25)
        paid_twice = Expense.objects.filter(payout_items__active=True).values("pk")
        self.assertEqual(
            paid_twice.count(), len(set(paid_twice.values_list("pk", flat=True)))
        )


class DuplicateHintTests(PayrollBase):
    def test_same_date_and_amount_is_flagged_for_hr(self):
        first = self.expense(self.alice, 100, status=Expense.SUBMITTED, vendor="Cafe")
        self.expense(self.alice, 100, status=Expense.SUBMITTED, vendor="Cafe again")
        self.expense(self.bob, 100, status=Expense.SUBMITTED)
        queue = self.client.get(reverse("expense-review"))
        flags = {
            e.vendor: e.possible_duplicate
            for e in queue.context["expenses"]
            if e.employee_id == self.alice
        }
        self.assertEqual(flags, {"Cafe": True, "Cafe again": True})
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
                    self.client_with(status).tabs()
        with self.assertRaisesMessage(sheets.SheetSyncError, "could not be reached"):
            self.client_with(raises=OSError("timeout")).tabs()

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


@mock.patch("expense.sheets.is_configured", return_value=True)
class ReviewFindingTests(PayrollBase):
    def setUp(self):
        super().setUp()
        self.fake = FakeSheets()
        patcher = mock.patch("expense.sheets.SheetClient", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def emails(self):
        key = [k for k in self.fake.cells if k.startswith(f"'{sheets.TAB}'!A9")]
        return [r[0] for r in self.fake.cells[key[-1]][1:]]

    def test_database_refuses_a_second_open_run(self, _on):
        fields = dict(period_start=TODAY, period_end=TODAY, cad_rate=1)
        PayoutRun.objects.create(**fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PayoutRun.objects.create(**fields)
        PayoutRun.objects.create(status=PayoutRun.PAID, **fields)

    def test_email_changed_after_preview_refreshes_it(self, _on):
        self.expense(self.alice, 100)
        start = TODAY.replace(day=1)
        key = self.preview(start, TODAY).context["preview_key"]
        self.alice.employee_work_info.email = "new@test.horilla"
        self.alice.employee_work_info.save()
        self.client.post(
            reverse("expense-payroll-prepare"),
            {"from": start, "to": TODAY, "preview_key": key, "rate": "1"},
        )
        self.assertFalse(PayoutRun.objects.exists())

    def test_email_shared_with_someone_not_paid_blocks_the_run(self, _on):
        self.expense(self.alice, 100)
        type(self.bob.employee_work_info).objects.entire().filter(
            employee_id=self.bob
        ).update(email="PAY-ALICE@test.horilla ")
        self.assertIsNone(self.create_run())

    def test_sharing_after_preparation_is_left_out_with_a_warning(self, _on):
        self.expense(self.alice, 100)
        run = self.create_run()
        type(self.bob.employee_work_info).objects.entire().filter(
            employee_id=self.bob
        ).update(email="pay-alice@test.horilla")
        response = self.client.post(
            reverse("expense-payroll-sync", args=[run.pk]), follow=True
        )
        self.assertNotIn("pay-alice@test.horilla", self.emails())
        self.assertContains(response, "share an email")

    def test_other_companies_stay_on_the_sheet_whatever_is_selected(self, _on):
        make_employee(company=make_company("Other Co"), email="far@test.horilla")
        session = self.client.session
        session["selected_company"] = str(self.company.pk)
        session.save()
        self.expense(self.alice, 100)
        self.create_run()
        self.assertIn("far@test.horilla", self.emails())

    def test_failed_cancellation_write_can_be_retried(self, _on):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.fake.fail = True
        response = self.client.post(
            reverse("expense-payroll-cancel", args=[run.pk]),
            {"reason": "x", "confirm": "1"},
            follow=True,
        )
        self.assertContains(response, "Update sheet again")
        self.assertContains(response, "Last update failed")
        self.fake.fail = False
        self.client.post(reverse("expense-payroll-sync", args=[run.pk]))
        self.assertEqual(
            self.fake.cells[f"'{sheets.TAB}'!A2:B2"], [["Sync status", "CANCELLED"]]
        )

    def test_history_failure_leaves_the_tab_unreadable(self, _on):
        self.expense(self.alice, 100)
        with mock.patch(
            "expense.sheets._upsert_history",
            side_effect=sheets.SheetSyncError("boom"),
        ):
            run = self.create_run()
        run.refresh_from_db()
        self.assertEqual(
            self.fake.cells[f"'{sheets.TAB}'!A2:B2"], [["Sync status", "SYNCING"]]
        )
        self.assertEqual(run.sheet_error, "boom")

    def test_a_crash_after_publishing_still_counts_as_handed_off(self, _on):
        self.expense(self.alice, 100)
        write_run = sheets.write_run

        class Crash(BaseException):
            pass

        def write_then_crash(*args, **kwargs):
            write_run(*args, **kwargs)
            raise Crash  # rolls the sync's transaction back

        with mock.patch("expense.sheets.write_run", write_then_crash):
            with self.assertRaises(Crash):
                self.create_run()
        run = PayoutRun.objects.get()
        self.assertTrue(run.handed_off)
        self.assertIn("did not finish", run.sheet_error)
        self.client.post(
            reverse("expense-payroll-cancel", args=[run.pk]), {"reason": "x"}
        )
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)

    def test_a_download_that_loses_to_a_cancel_hands_out_nothing(self, _on):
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

    def test_key_that_is_not_an_object_means_not_connected(self, _on):
        with mock.patch.dict(
            "os.environ", {"GOOGLE_SERVICE_ACCOUNT_JSON": '["invalid"]'}
        ):
            self.assertIsNone(sheets._key_info())
            self.assertEqual(sheets.service_account_email(), "")

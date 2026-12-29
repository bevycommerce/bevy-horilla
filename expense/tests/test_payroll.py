"""
Payroll handoff: approved expenses go into a payroll run, the run is
downloaded for the salary workbook, then marked paid (or cancelled, which
frees its expenses). An expense can be in only one active run.
"""

import csv
import io
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth.models import Group, Permission
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from expense import sheets
from expense.models import Expense, ExpenseReview, PayoutRun, PayoutRunItem
from horilla import testkit
from horilla.testkit import make_company, make_user
from notifications.models import Notification

TODAY = date.today()


def make_employee(**kwargs):
    """An employee whose work email is ``email``: payroll matches only on it."""
    employee = testkit.make_employee(**kwargs)
    info = employee.employee_work_info
    type(info).objects.entire().filter(pk=info.pk).update(email=kwargs["email"])
    employee.employee_work_info.refresh_from_db()
    return employee


def grant(user, *codenames):
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="expense", codename__in=codenames
        )
    )


class PayrollBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = make_company("Payroll Co")
        cls.alice_user = make_user("pay-alice")
        cls.alice = make_employee(
            company=cls.company, email="Pay-Alice@Test.Horilla", user=cls.alice_user
        )
        cls.bob_user = make_user("pay-bob")
        cls.bob = make_employee(
            company=cls.company, email="pay-bob@test.horilla", user=cls.bob_user
        )
        cls.hr_user = make_user("pay-hr")
        make_employee(
            company=cls.company, email="pay-hr@test.horilla", user=cls.hr_user
        )
        grant(cls.hr_user, "change_expense", "view_expense")

    def setUp(self):
        # Never reach a real sheet, whatever the developer's .env holds.
        patcher = mock.patch.dict(
            "os.environ",
            {"PAYROLL_EXPENSE_SHEET_ID": "", "GOOGLE_SERVICE_ACCOUNT_JSON": ""},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.hr_user)

    def expense(
        self,
        employee,
        amount,
        when=TODAY,
        status=Expense.APPROVED,
        vendor="Cafe",
        currency="BDT",
    ):
        expense = Expense.objects.create(
            employee_id=employee,
            expense_date=when,
            vendor=vendor,
            description="Client lunch",
            amount=amount,
            currency=currency,
            status=status,
        )
        if status == Expense.APPROVED:
            ExpenseReview.objects.create(
                expense=expense,
                action=ExpenseReview.APPROVED,
                actor=self.hr_user,
                actor_name="Pay HR",
                snapshot=expense.snapshot(),
            )
        return expense

    def preview(self, start, end, older="1"):
        return self.client.get(
            reverse("expense-payroll-prepare"),
            {"from": start.isoformat(), "to": end.isoformat(), "older": older},
        )

    def create_run(self, start=None, end=TODAY, older="1"):
        start = start or TODAY.replace(day=1)
        shown = self.preview(start, end, older).context["preview_key"]
        self.last_response = self.client.post(
            reverse("expense-payroll-prepare"),
            {
                "from": start.isoformat(),
                "to": end.isoformat(),
                "older": older,
                "preview_key": shown,
            },
            follow=True,
        )
        return PayoutRun.objects.order_by("id").last()

    def totals(self, run):
        page = self.client.get(reverse("expense-payroll-run", args=[run.pk]))
        return page.context["totals"]

    def mark_paid(self, run, without_cad="1"):
        # Without a connected Sheet no CAD can be read, so HR confirm that.
        return self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": without_cad},
        )


class PrepareRunTests(PayrollBase):
    def test_preview_takes_only_approved_unpaid_expenses_up_to_period_end(self):
        start = TODAY - timedelta(days=10)
        inside = self.expense(self.alice, 100, TODAY - timedelta(days=2))
        older = self.expense(self.alice, 40, start - timedelta(days=30))
        self.expense(self.bob, 70, TODAY + timedelta(days=1))  # after the period
        self.expense(self.bob, 50, status=Expense.SUBMITTED)
        self.expense(self.bob, 60, status=Expense.REJECTED)
        self.expense(self.bob, 80, status=Expense.LEGACY)

        response = self.preview(start, TODAY)
        self.assertEqual(
            {e.pk for e in response.context["expenses"]}, {inside.pk, older.pk}
        )
        self.assertEqual(response.context["totals"], [("BDT", 140)])
        self.assertEqual(response.context["older_count"], 1)
        self.assertEqual(response.context["later_count"], 1)
        person = response.context["people"][0]
        # The email is matched in lower case, as the salary sheet matches it.
        self.assertEqual(person["employee_email"], "pay-alice@test.horilla")
        self.assertEqual((person["count"], person["totals"]), (2, [("BDT", 140)]))

        without_older = self.preview(start, TODAY, older="0")
        self.assertEqual([e.pk for e in without_older.context["expenses"]], [inside.pk])
        self.assertEqual(without_older.context["older_left_out"], 1)

    def test_preview_does_not_create_anything(self):
        self.expense(self.alice, 100)
        self.preview(TODAY.replace(day=1), TODAY)
        self.assertFalse(PayoutRun.objects.exists())

    def test_create_run_reserves_expenses_with_totals_and_identity(self):
        a1 = self.expense(self.alice, 100)
        a2 = self.expense(self.alice, 25)
        b1 = self.expense(self.bob, 70)
        run = self.create_run()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        self.assertEqual(self.totals(run), [("BDT", 195)])
        self.assertEqual(
            set(run.items.values_list("expense_id", flat=True)), {a1.pk, a2.pk, b1.pk}
        )
        item = run.items.get(expense=a1)
        self.assertEqual(item.employee_email, "pay-alice@test.horilla")
        self.assertTrue(run.code.startswith(f"PAY-{TODAY:%Y%m}-"))
        # Reserved expenses are not offered to the next run.
        self.assertEqual(
            list(self.preview(TODAY.replace(day=1), TODAY).context["expenses"]), []
        )
        a1.refresh_from_db()
        self.assertEqual(a1.status, Expense.APPROVED)

    def test_stale_preview_is_refused(self):
        self.expense(self.alice, 100)
        start = TODAY.replace(day=1)
        shown = self.preview(start, TODAY).context["preview_key"]
        self.expense(self.bob, 70)  # approved after the preview was opened
        response = self.client.post(
            reverse("expense-payroll-prepare"),
            {
                "from": start.isoformat(),
                "to": TODAY.isoformat(),
                "older": "1",
                "preview_key": shown,
            },
            follow=True,
        )
        self.assertFalse(PayoutRun.objects.exists())
        self.assertContains(response, "changed since you opened")

    def test_invalid_period_is_refused(self):
        response = self.preview(TODAY, TODAY - timedelta(days=1))
        self.assertRedirects(
            response, reverse("expense-payroll"), fetch_redirect_response=False
        )

    def test_database_allows_one_active_run_per_expense(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        other = PayoutRun.objects.create(
            period_start=TODAY,
            period_end=TODAY,
            status=PayoutRun.PAID,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            PayoutRunItem.objects.create(
                run=other,
                expense=expense,
                amount=100,
                currency="BDT",
                employee=self.alice,
                employee_name="A",
            )
        # A cancelled (inactive) item does not block a new run.
        run.items.update(active=False)
        PayoutRunItem.objects.create(
            run=other,
            expense=expense,
            amount=100,
            currency="BDT",
            employee=self.alice,
            employee_name="A",
        )

    def test_default_period_starts_after_last_run(self):
        self.expense(self.alice, 100, TODAY - timedelta(days=10))
        self.create_run(start=TODAY - timedelta(days=20), end=TODAY - timedelta(days=5))
        home = self.client.get(reverse("expense-payroll"))
        self.assertEqual(
            home.context["period_from"], (TODAY - timedelta(days=4)).isoformat()
        )
        self.assertEqual(home.context["period_to"], TODAY.isoformat())


class ExportTests(PayrollBase):
    def test_excel_lists_every_claim_in_its_currency_and_guards_formulas(self):
        self.expense(self.alice, "100.50", vendor='=HYPERLINK("http://x")')
        usd = self.expense(self.alice, 25, currency="USD")
        run = self.create_run()
        response = self.client.get(
            reverse("expense-payroll-export", args=[run.pk, "xlsx"])
        )
        self.assertIn(f"{run.code}-expenses.xlsx", response["Content-Disposition"])
        rows = list(load_workbook(io.BytesIO(response.content)).active.values)
        self.assertEqual(list(rows[0]), sheets.HEADERS)
        by_id = {row[0]: row for row in rows[1:]}
        self.assertEqual(by_id[usd.claim_id][8:11], (25, "USD", "Approved"))
        self.assertIn(
            ('\'=HYPERLINK("http://x")', 100.5), [(r[6], r[8]) for r in rows[1:]]
        )
        run.refresh_from_db()
        self.assertIsNotNone(run.downloaded_at)

    def test_csv_has_one_row_per_claim(self):
        self.expense(self.alice, 100)
        self.expense(self.alice, 25)
        run = self.create_run()
        response = self.client.get(
            reverse("expense-payroll-export", args=[run.pk, "csv"])
        )
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertEqual(rows[0], sheets.HEADERS)
        self.assertEqual(sorted(r[8] for r in rows[1:]), ["100.00", "25.00"])

    def test_unknown_format_is_not_found(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        url = reverse("expense-payroll-export", args=[run.pk, "pdf"])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_cancelled_run_cannot_be_downloaded(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.client.post(
            reverse("expense-payroll-cancel", args=[run.pk]), {"reason": "Wrong dates"}
        )
        response = self.client.get(
            reverse("expense-payroll-export", args=[run.pk, "xlsx"])
        )
        self.assertEqual(response.status_code, 302)


class CloseRunTests(PayrollBase):
    def test_mark_paid_pays_every_expense_records_history_and_notifies(self):
        a = self.expense(self.alice, 100)
        b = self.expense(self.bob, 70)
        run = self.create_run()
        response = self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {
                "paid_on": TODAY.isoformat(),
                "reference": "Dec salary",
                "without_cad": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        run.refresh_from_db()
        self.assertEqual(
            (run.status, run.paid_on, run.payment_reference),
            (PayoutRun.PAID, TODAY, "Dec salary"),
        )
        for expense in (a, b):
            expense.refresh_from_db()
            self.assertEqual(expense.status, Expense.PAID)
            self.assertEqual(expense.reviews.last().action, ExpenseReview.PAID)
            self.assertIn(run.code, expense.reviews.last().note)
            self.assertFalse(expense.is_editable)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.alice_user, verb__icontains="paid"
            ).exists()
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.bob_user, verb__icontains="paid"
            ).exists()
        )
        # Paid expenses never go into another run, and a paid run is not cancelled.
        self.assertEqual(
            list(self.preview(TODAY.replace(day=1), TODAY).context["expenses"]), []
        )
        self.client.post(
            reverse("expense-payroll-cancel", args=[run.pk]), {"reason": "x"}
        )
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PAID)

    def test_paid_date_must_be_given_and_not_in_future(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        for paid_on in ("", (TODAY + timedelta(days=1)).isoformat()):
            # With the CAD confirmation given, only the date can stop it.
            response = self.client.post(
                reverse("expense-payroll-paid", args=[run.pk]),
                {"paid_on": paid_on, "without_cad": "1"},
                follow=True,
            )
            self.assertContains(response, "Enter the date the money was sent")
            run.refresh_from_db()
            self.assertEqual(run.status, PayoutRun.PREPARED)

    def test_second_mark_paid_changes_nothing(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        url = reverse("expense-payroll-paid", args=[run.pk])
        self.client.post(url, {"paid_on": TODAY.isoformat(), "without_cad": "1"})
        self.client.post(url, {"paid_on": TODAY.isoformat(), "without_cad": "1"})
        self.assertEqual(expense.reviews.filter(action=ExpenseReview.PAID).count(), 1)

    def test_cancel_needs_a_reason_and_frees_the_expenses(self):
        expense = self.expense(self.alice, 100)
        run = self.create_run()
        url = reverse("expense-payroll-cancel", args=[run.pk])
        self.client.post(url, {"reason": ""})
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        self.client.post(url, {"reason": "Wrong period"})
        run.refresh_from_db()
        self.assertEqual(
            (run.status, run.cancel_reason), (PayoutRun.CANCELLED, "Wrong period")
        )
        # Totals stay for the record; the expense is free for the next run.
        self.assertEqual(self.totals(run), [("BDT", 100)])
        self.assertEqual(
            [
                e.pk
                for e in self.preview(TODAY.replace(day=1), TODAY).context["expenses"]
            ],
            [expense.pk],
        )
        self.assertEqual(self.create_run().items.get().expense, expense)

    def test_cancel_after_download_needs_confirmation(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.client.get(reverse("expense-payroll-export", args=[run.pk, "csv"]))
        url = reverse("expense-payroll-cancel", args=[run.pk])
        self.client.post(url, {"reason": "Wrong period"})
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        self.client.post(url, {"reason": "Wrong period", "confirm": "1"})
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.CANCELLED)

    def test_pages_render_in_every_state(self):
        self.assertContains(
            self.client.get(reverse("expense-payroll")), "No payroll runs yet"
        )
        empty = self.preview(TODAY.replace(day=1), TODAY)
        self.assertContains(empty, "Nothing to pay for these dates")
        self.expense(self.alice, 100)
        run = self.create_run()
        page = reverse("expense-payroll-run", args=[run.pk])
        self.assertContains(self.client.get(page), "Mark as paid")
        self.assertContains(self.client.get(reverse("expense-payroll")), run.code)
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "reference": "REF-9", "without_cad": "1"},
        )
        paid = self.client.get(page)
        self.assertContains(paid, "REF-9")
        self.assertNotContains(paid, "Cancel run")
        self.expense(self.bob, 70)
        second = self.create_run()
        self.client.post(
            reverse("expense-payroll-cancel", args=[second.pk]), {"reason": "Duplicate"}
        )
        cancelled = self.client.get(reverse("expense-payroll-run", args=[second.pk]))
        self.assertContains(cancelled, "Duplicate")
        self.assertNotContains(cancelled, "Download Excel")

    def test_close_actions_are_post_only(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        for name in ("expense-payroll-paid", "expense-payroll-cancel"):
            self.assertEqual(
                self.client.get(reverse(name, args=[run.pk])).status_code, 405
            )


class ExpensePageTests(PayrollBase):
    def test_employee_sees_where_the_money_is(self):
        expense = self.expense(self.alice, 100)
        self.client.force_login(self.alice_user)
        page = self.client.get(reverse("expense-detail", args=[expense.pk]))
        self.assertContains(page, "added to the next payroll run")
        self.client.force_login(self.hr_user)
        run = self.create_run()
        self.client.force_login(self.alice_user)
        page = self.client.get(reverse("expense-detail", args=[expense.pk]))
        self.assertContains(page, f"included in payroll run {run.code}")
        self.assertNotContains(page, reverse("expense-payroll-run", args=[run.pk]))
        self.client.force_login(self.hr_user)
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1"},
        )
        self.client.force_login(self.alice_user)
        page = self.client.get(reverse("expense-detail", args=[expense.pk]))
        self.assertContains(page, "Paid with payroll")

    def test_review_queue_has_paid_tab(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1"},
        )
        queue = self.client.get(reverse("expense-review"), {"status": "paid"})
        self.assertEqual(len(queue.context["expenses"]), 1)


class PayrollAccessTests(PayrollBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from base.models import CompanyGroupAssignment

        cls.other_company = make_company("Other Payroll Co")
        cls.outsider_user = make_user("pay-outsider")
        cls.outsider = make_employee(
            company=cls.other_company,
            email="pay-outsider@test.horilla",
            user=cls.outsider_user,
        )
        group = Group.objects.create(name="Payroll HR (scope test)")
        group.permissions.add(
            *Permission.objects.filter(
                content_type__app_label="expense",
                codename__in=["change_expense", "view_expense"],
            )
        )
        cls.other_hr = make_user("pay-other-hr")
        make_employee(
            company=cls.other_company,
            email="pay-other-hr@test.horilla",
            user=cls.other_hr,
        )
        CompanyGroupAssignment.objects.create(
            user=cls.other_hr, company=cls.other_company, group=group
        )

    def login_other_hr(self):
        self.client.force_login(self.other_hr)
        session = self.client.session
        session["selected_company"] = str(self.other_company.pk)
        session.save()

    def test_employee_without_permission_is_refused(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        self.client.force_login(self.alice_user)
        for url in (
            reverse("expense-payroll"),
            reverse("expense-payroll-prepare") + f"?from={TODAY}&to={TODAY}",
            reverse("expense-payroll-run", args=[run.pk]),
            reverse("expense-payroll-export", args=[run.pk, "xlsx"]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertNotEqual(response.status_code, 200)
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1"},
        )
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)

    def test_hr_of_another_company_sees_only_their_company(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        theirs = self.expense(self.outsider, 55)
        self.login_other_hr()
        self.assertEqual(
            self.client.get(reverse("expense-payroll-run", args=[run.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("expense-payroll-export", args=[run.pk, "csv"])
            ).status_code,
            404,
        )
        self.client.post(
            reverse("expense-payroll-paid", args=[run.pk]),
            {"paid_on": TODAY.isoformat(), "without_cad": "1"},
        )
        run.refresh_from_db()
        self.assertEqual(run.status, PayoutRun.PREPARED)
        home = self.client.get(reverse("expense-payroll"))
        self.assertEqual(home.context["runs"], [])
        preview = self.preview(TODAY.replace(day=1), TODAY)
        self.assertEqual([e.pk for e in preview.context["expenses"]], [theirs.pk])

    def test_approving_does_not_name_another_companys_open_run(self):
        self.expense(self.alice, 100)
        run = self.create_run()
        theirs = self.expense(self.outsider, 55, status=Expense.SUBMITTED)
        self.login_other_hr()
        page = self.client.post(
            reverse("expense-decide", args=[theirs.pk]),
            {"decision": "approve", "revision": theirs.current_revision()},
            follow=True,
        )
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, Expense.APPROVED)
        self.assertContains(page, "This claim waits for the next run")
        self.assertNotContains(page, run.code)

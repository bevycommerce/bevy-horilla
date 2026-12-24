"""
The People Ops page: what an employee and HR see, and the insurance link.
"""

from datetime import date, timedelta

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from expense.models import Expense, ExpenseReview, PayoutRun, PayoutRunItem
from horilla.testkit import make_company, make_employee, make_user
from people_ops.models import PeopleOpsSettings

PORTAL = "https://script.google.com/a/macros/example.com/s/abc/exec"


class OverviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        company = make_company("People Ops Co")
        cls.employee_user = make_user("po-employee")
        cls.employee = make_employee(
            company=company, email="po-employee@test.horilla", user=cls.employee_user
        )
        cls.hr_user = make_user("po-hr")
        make_employee(company=company, email="po-hr@test.horilla", user=cls.hr_user)
        cls.hr_user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="expense",
                codename__in=["change_expense", "view_expense"],
            ),
            Permission.objects.get(
                content_type__app_label="people_ops",
                codename="change_peopleopssettings",
            ),
        )

    def setUp(self):
        # Start each test without a link (the migration sets the company's).
        PeopleOpsSettings.objects.update_or_create(
            pk=1, defaults={"insurance_portal_url": ""}
        )

    def expense(self, status, amount=100, vendor="Cafe"):
        return Expense.objects.create(
            employee_id=self.employee,
            expense_date=date.today(),
            vendor=vendor,
            description="Lunch",
            amount=amount,
            currency="BDT",
            status=status,
        )

    def test_signed_out_is_sent_to_login(self):
        response = self.client.get(reverse("people-ops"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_employee_sees_own_expenses_but_no_hr_queue(self):
        rejected = self.expense(Expense.REJECTED, vendor="Taxi")
        self.expense(Expense.SUBMITTED)
        self.expense(Expense.APPROVED)
        self.client.force_login(self.employee_user)
        page = self.client.get(reverse("people-ops"))
        self.assertEqual(page.status_code, 200)
        self.assertIsNone(page.context["hr"])
        mine = page.context["mine"]
        self.assertEqual([e.pk for e in mine["rejected"]], [rejected.pk])
        self.assertEqual((mine["submitted"], mine["approved_waiting"]), (1, 1))
        self.assertContains(page, reverse("expense-edit", args=[rejected.pk]))
        self.assertNotContains(page, "Waiting on HR")
        self.assertNotContains(page, "Page settings")

    def test_employee_sees_in_payroll_and_paid_amounts(self):
        reserved = self.expense(Expense.APPROVED, amount=300)
        run = PayoutRun.objects.create(
            period_start=date.today(), period_end=date.today()
        )
        PayoutRunItem.objects.create(
            run=run,
            expense=reserved,
            amount=300,
            currency="BDT",
            employee=self.employee,
            employee_name="E",
        )
        paid = self.expense(Expense.PAID, amount=120)
        self.pay(paid, date.today() - timedelta(days=89))
        # Sent 91 days ago, though HR recorded it today: older than 90 days.
        late = self.expense(Expense.PAID, amount=7)
        self.pay(late, date.today() - timedelta(days=91))
        ExpenseReview.objects.create(
            expense=late, action=ExpenseReview.PAID, snapshot={}
        )
        self.client.force_login(self.employee_user)
        mine = self.client.get(reverse("people-ops")).context["mine"]
        self.assertEqual(
            (mine["in_payroll"], mine["in_payroll_total"]), (1, [("BDT", 300)])
        )
        self.assertEqual(mine["approved_waiting"], 0)
        self.assertEqual(mine["paid_total_90d"], [("BDT", 120)])

    def pay(self, expense, paid_on):
        run = PayoutRun.objects.create(
            period_start=paid_on,
            period_end=paid_on,
            status=PayoutRun.PAID,
            paid_on=paid_on,
        )
        PayoutRunItem.objects.create(
            run=run,
            expense=expense,
            amount=expense.amount,
            currency="BDT",
            employee=self.employee,
            employee_name="E",
        )

    def test_approved_without_currency_is_not_promised_to_payroll(self):
        Expense.objects.filter(pk=self.expense(Expense.APPROVED).pk).update(currency="")
        self.client.force_login(self.employee_user)
        page = self.client.get(reverse("people-ops"))
        mine = page.context["mine"]
        self.assertEqual((mine["approved_waiting"], mine["needs_currency"]), (0, 1))
        self.assertContains(page, "has no currency")
        self.assertNotContains(page, "will go in the next payroll")

    def test_waiting_time_counts_from_submission_not_the_draft(self):
        expense = self.expense(Expense.SUBMITTED)
        started = timezone.now() - timedelta(days=23)
        Expense.objects.filter(pk=expense.pk).update(created_at=started)
        ExpenseReview.objects.create(
            expense=expense, action=ExpenseReview.SUBMITTED, snapshot={}
        )
        self.client.force_login(self.hr_user)
        hr = self.client.get(reverse("people-ops")).context["hr"]
        self.assertEqual(hr["review_oldest_days"], 0)

    def test_hr_sees_what_is_waiting(self):
        self.expense(Expense.SUBMITTED, amount=40)
        self.expense(Expense.SUBMITTED, amount=60)
        self.expense(Expense.APPROVED, amount=500)
        self.client.force_login(self.hr_user)
        page = self.client.get(reverse("people-ops"))
        hr = page.context["hr"]
        self.assertEqual((hr["review_count"], hr["review_total"]), (2, [("BDT", 100)]))
        self.assertEqual(
            (hr["payroll_count"], hr["payroll_total"]), (1, [("BDT", 500)])
        )
        self.assertContains(page, reverse("expense-review"))
        self.assertContains(page, reverse("expense-payroll"))

    def test_insurance_link_hidden_until_hr_sets_it(self):
        self.client.force_login(self.employee_user)
        self.assertEqual(
            self.client.get(reverse("people-ops-insurance")).status_code, 404
        )
        self.assertNotContains(
            self.client.get(reverse("people-ops")), "Insurance claims"
        )

        self.client.force_login(self.hr_user)
        self.client.post(
            reverse("people-ops-settings"), {"insurance_portal_url": PORTAL}
        )
        self.assertEqual(PeopleOpsSettings.load().insurance_portal_url, PORTAL)

        self.client.force_login(self.employee_user)
        self.assertContains(self.client.get(reverse("people-ops")), "Insurance claims")
        response = self.client.get(reverse("people-ops-insurance"))
        self.assertRedirects(response, PORTAL, fetch_redirect_response=False)

    def test_only_https_links_are_saved(self):
        self.client.force_login(self.hr_user)
        for bad in (
            "http://example.com",
            "javascript:alert(1)",
            "example.com",
            "https://[example.com",
        ):
            with self.subTest(url=bad):
                response = self.client.post(
                    reverse("people-ops-settings"), {"insurance_portal_url": bad}
                )
                # Refused with the message, not an error page.
                self.assertEqual(response.status_code, 302)
                self.assertEqual(PeopleOpsSettings.load().insurance_portal_url, "")

    def test_employee_cannot_change_settings(self):
        self.client.force_login(self.employee_user)
        response = self.client.post(
            reverse("people-ops-settings"), {"insurance_portal_url": PORTAL}
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(PeopleOpsSettings.load().insurance_portal_url, "")

    def test_sidebar_lists_people_ops_and_insurance_once_set(self):
        from horilla.config import get_MENUS

        self.client.force_login(self.employee_user)
        page = self.client.get(reverse("people-ops"))
        menus = get_MENUS(page.wsgi_request)["sidebar"]
        people_ops = next(m for m in menus if m["app"] == "people_ops")
        self.assertEqual([str(s["menu"]) for s in people_ops["submenu"]], ["Overview"])

        PeopleOpsSettings.objects.update_or_create(
            pk=1, defaults={"insurance_portal_url": PORTAL}
        )
        page = self.client.get(reverse("people-ops"))
        page.wsgi_request._horilla_menus = None
        menus = get_MENUS(page.wsgi_request)["sidebar"]
        people_ops = next(m for m in menus if m["app"] == "people_ops")
        self.assertEqual(
            [str(s["menu"]) for s in people_ops["submenu"]],
            ["Overview", "Insurance Claims"],
        )


class DefaultInsuranceLinkTests(TestCase):
    def test_migration_sets_the_company_portal(self):
        self.assertEqual(
            PeopleOpsSettings.load().insurance_portal_url, "https://www.bilil.net:7090/"
        )


class PermissionScreenTests(TestCase):
    def test_hr_can_grant_the_new_permissions_in_horilla(self):
        from base.views import _build_permission_matrix

        matrix, _hidden = _build_permission_matrix()
        rows = {
            module["app"]: [m["model_name"] for m in module["app_models"]]
            for module in matrix
        }
        self.assertEqual(rows["Expense Submission"], ["expense"])
        self.assertEqual(rows["People Ops"], ["peopleopssettings"])

"""
Expense review workflow: an employee submits, HR approves or rejects with a
note, a rejected expense is edited and resubmitted, and every step is kept in
an append-only history. Approved and legacy expenses can no longer change.
"""

import shutil
import tempfile
from datetime import date, datetime
from datetime import timezone as dt_timezone
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from expense.models import Expense, ExpenseCategory, ExpenseProof, ExpenseReview
from horilla.testkit import make_company, make_employee, make_user
from notifications.models import Notification


def grant(user, codename):
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="expense", codename=codename)
    )


def receipt(name="receipt.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4 test", content_type="application/pdf")


class ExpenseWorkflowBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        company = make_company("Expense Co")
        cls.category = ExpenseCategory.objects.get(name="Lunch / Meals")
        cls.employee_user = make_user("exp-employee")
        cls.employee = make_employee(
            company=company, email="exp-employee@test.horilla", user=cls.employee_user
        )
        cls.hr_user = make_user("exp-hr")
        cls.hr = make_employee(
            company=company, email="exp-hr@test.horilla", user=cls.hr_user
        )
        grant(cls.hr_user, "change_expense")
        grant(cls.hr_user, "view_expense")
        cls.other_user = make_user("exp-other")
        make_employee(
            company=company, email="exp-other@test.horilla", user=cls.other_user
        )

    def setUp(self):
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=media_root)
        media.enable()
        self.addCleanup(media.disable)

    def as_user(self, user):
        self.client.logout()
        self.client.force_login(user)

    def submit(self, **overrides):
        self.as_user(self.employee_user)
        data = {
            "expense_date": date.today().isoformat(),
            "vendor": "Cafe",
            "description": "Client lunch",
            "amount": "850",
            "category": self.category.pk,
            "currency": "BDT",
            "proofs": [receipt()],
        }
        data.update(overrides)
        self.client.post(reverse("expense-submit"), data)
        return Expense.objects.latest("id")

    def decide(self, expense, decision, note="", user=None, revision=None):
        """Decide from a page showing ``revision`` (by default the current one)."""
        self.as_user(user or self.hr_user)
        if revision is None:
            revision = expense.current_revision()
        return self.client.post(
            reverse("expense-decide", args=[expense.pk]),
            {"decision": decision, "note": note, "revision": revision},
        )

    def edit(self, expense, **overrides):
        self.as_user(self.employee_user)
        data = {
            "expense_date": expense.expense_date.isoformat(),
            "vendor": expense.vendor,
            "description": expense.description,
            "amount": str(expense.amount),
            "category": expense.category_id or self.category.pk,
            "currency": expense.currency or "BDT",
            "revision": expense.current_revision(),
        }
        data.update(overrides)
        return self.client.post(reverse("expense-edit", args=[expense.pk]), data)

    def actions(self, expense):
        return list(expense.reviews.values_list("action", flat=True))


class SubmitTests(ExpenseWorkflowBase):
    @override_settings(TIME_ZONE="Asia/Dhaka")
    def test_today_in_dhaka_is_not_a_future_date(self):
        # 09:00 in Dhaka is still the day before in UTC-5, where staging ran.
        dhaka_morning = datetime(2027, 3, 15, 3, 0, tzinfo=dt_timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=dhaka_morning):
            self.as_user(self.employee_user)
            page = self.client.get(reverse("expense-submit"))
            self.assertContains(page, 'max="2027-03-15"')
            expense = self.submit(expense_date="2027-03-15")
            self.assertEqual(expense.expense_date.isoformat(), "2027-03-15")
            self.assertEqual(expense.status, Expense.SUBMITTED)

    def test_a_category_that_is_not_a_plain_number_is_a_field_error(self):
        self.as_user(self.employee_user)
        for value in ("²", "9" * 30):
            response = self.client.post(
                reverse("expense-submit"),
                {
                    "expense_date": date.today().isoformat(),
                    "vendor": "Cafe",
                    "description": "Client lunch",
                    "amount": "850",
                    "category": value,
                    "currency": "BDT",
                    "proofs": [receipt()],
                },
            )
            self.assertContains(response, "Choose a category.")
        self.assertFalse(Expense.objects.exists())

    def test_the_amount_field_keeps_a_dot_in_every_language(self):
        expense = self.submit(amount="850.50")
        self.as_user(self.employee_user)
        # The language switcher's cookie is what picks German here.
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "de"
        page = self.client.get(reverse("expense-edit", args=[expense.pk]))
        self.assertContains(page, 'value="850.50"')

    def test_a_bill_the_server_cannot_store_is_reported_on_the_form(self):
        # Staging once had an uploads folder the app could not write to.
        storage = ExpenseProof._meta.get_field("file").storage
        before = Expense.objects.count()
        with mock.patch.object(
            storage, "save", side_effect=PermissionError(13, "Permission denied")
        ):
            self.as_user(self.employee_user)
            response = self.client.post(
                reverse("expense-submit"),
                {
                    "expense_date": date.today().isoformat(),
                    "vendor": "Cafe",
                    "description": "Client lunch",
                    "amount": "850",
                    "category": self.category.pk,
                    "currency": "BDT",
                    "proofs": [receipt()],
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The bill could not be saved")
        self.assertEqual(Expense.objects.count(), before)

    def test_new_expense_is_submitted_with_history(self):
        expense = self.submit()
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.assertEqual(self.actions(expense), [ExpenseReview.SUBMITTED])
        review = expense.reviews.get()
        self.assertEqual(review.actor, self.employee_user)
        self.assertEqual(review.snapshot["amount"], "850.00")
        self.assertEqual(len(review.snapshot["proof_ids"]), 1)

    def test_submission_rules_unchanged(self):
        self.as_user(self.employee_user)
        base = {
            "expense_date": date.today().isoformat(),
            "vendor": "Cafe",
            "description": "Lunch",
            "category": self.category.pk,
            "currency": "BDT",
        }
        # more than 2 decimals, and no proof file
        self.client.post(
            reverse("expense-submit"),
            {**base, "amount": "12.555", "proofs": [receipt()]},
        )
        self.client.post(reverse("expense-submit"), {**base, "amount": "12"})
        self.assertFalse(Expense.objects.exists())


class DecisionTests(ExpenseWorkflowBase):
    def test_hr_approves_and_employee_is_notified(self):
        expense = self.submit()
        self.decide(expense, "approve")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.APPROVED)
        self.assertEqual(
            self.actions(expense), [ExpenseReview.SUBMITTED, ExpenseReview.APPROVED]
        )
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.employee_user, verb__contains="approved"
            ).exists()
        )

    def test_reject_needs_a_note(self):
        expense = self.submit()
        self.decide(expense, "reject", note="   ")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.decide(expense, "reject", note="Receipt is unreadable")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.REJECTED)
        self.assertEqual(expense.reviews.last().note, "Receipt is unreadable")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.employee_user, verb__contains="rejected"
            ).exists()
        )

    def test_already_decided_expense_is_not_decided_again(self):
        expense = self.submit()
        self.decide(expense, "approve")
        self.decide(expense, "reject", note="Changed my mind")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.APPROVED)
        self.assertEqual(expense.reviews.count(), 2)

    def test_without_permission_queue_and_decision_are_refused(self):
        expense = self.submit()
        self.as_user(self.other_user)
        # Horilla's refusal: back to the previous page with a message.
        response = self.client.get(reverse("expense-review"))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("expenses", response.context or {})
        response = self.decide(expense, "approve", user=self.other_user)
        self.assertEqual(response.status_code, 302)
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)

    def test_decide_is_post_only(self):
        expense = self.submit()
        self.as_user(self.hr_user)
        response = self.client.get(reverse("expense-decide", args=[expense.pk]))
        self.assertEqual(response.status_code, 405)

    def test_reviewer_cannot_decide_own_expense(self):
        self.as_user(self.hr_user)
        self.client.post(
            reverse("expense-submit"),
            {
                "expense_date": date.today().isoformat(),
                "vendor": "Taxi",
                "description": "Airport",
                "amount": "40",
                "category": self.category.pk,
                "currency": "BDT",
                "proofs": [receipt()],
            },
        )
        own = Expense.objects.get(employee_id=self.hr)
        self.decide(own, "approve")
        own.refresh_from_db()
        self.assertEqual(own.status, Expense.SUBMITTED)

    def test_superuser_may_decide_own_expense(self):
        admin = make_user("exp-admin", is_superuser=True)
        admin_employee = make_employee(
            company=self.employee.employee_work_info.company_id,
            email="exp-admin@test.horilla",
            user=admin,
        )
        own = Expense.objects.create(
            employee_id=admin_employee,
            expense_date=date.today(),
            vendor="Hotel",
            description="Trip",
            amount=100,
            currency="BDT",
        )
        self.decide(own, "approve", user=admin)
        own.refresh_from_db()
        self.assertEqual(own.status, Expense.APPROVED)

    def test_queue_shows_only_submitted_by_default(self):
        waiting = self.submit(vendor="Waiting")
        done = self.submit(vendor="Done")
        self.decide(done, "approve")
        Expense.objects.create(
            employee_id=self.employee,
            expense_date=date.today(),
            vendor="Old",
            description="x",
            amount=1,
            status=Expense.LEGACY,
        )
        self.as_user(self.hr_user)
        response = self.client.get(reverse("expense-review"))
        self.assertEqual([e.pk for e in response.context["expenses"]], [waiting.pk])
        response = self.client.get(reverse("expense-review") + "?status=approved")
        self.assertEqual([e.pk for e in response.context["expenses"]], [done.pk])


class EditAndResubmitTests(ExpenseWorkflowBase):
    def test_employee_edits_submitted_expense(self):
        expense = self.submit()
        self.edit(expense, amount="900")
        expense.refresh_from_db()
        self.assertEqual(expense.amount, 900)
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.assertEqual(
            self.actions(expense), [ExpenseReview.SUBMITTED, ExpenseReview.EDITED]
        )

    def test_rejected_expense_is_resubmitted_and_history_kept(self):
        expense = self.submit()
        self.decide(expense, "reject", note="Wrong amount")
        self.edit(expense, amount="800", proofs=[receipt("clearer.pdf")])
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.assertEqual(expense.amount, 800)
        self.assertEqual(expense.proofs.count(), 2)
        self.assertEqual(
            self.actions(expense),
            [
                ExpenseReview.SUBMITTED,
                ExpenseReview.REJECTED,
                ExpenseReview.RESUBMITTED,
            ],
        )
        rejection = expense.reviews.get(action=ExpenseReview.REJECTED)
        self.assertEqual(rejection.note, "Wrong amount")
        self.assertEqual(rejection.snapshot["amount"], "850.00")
        # The HR person who rejected it hears it is back.
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.hr_user, verb__contains="resubmitted"
            ).exists()
        )

    def test_approved_expense_is_locked(self):
        expense = self.submit()
        self.decide(expense, "approve")
        self.edit(expense, amount="1")
        expense.refresh_from_db()
        self.assertEqual(expense.amount, 850)
        self.assertEqual(expense.status, Expense.APPROVED)

    def test_legacy_expense_is_locked(self):
        legacy = Expense.objects.create(
            employee_id=self.employee,
            expense_date=date.today(),
            vendor="Old",
            description="x",
            amount=5,
            status=Expense.LEGACY,
        )
        self.edit(legacy, amount="1")
        self.decide(legacy, "approve")
        legacy.refresh_from_db()
        self.assertEqual((legacy.amount, legacy.status), (5, Expense.LEGACY))
        self.assertFalse(legacy.reviews.exists())

    def test_only_the_owner_can_edit(self):
        expense = self.submit()
        self.as_user(self.hr_user)
        response = self.client.post(
            reverse("expense-edit", args=[expense.pk]),
            {
                "expense_date": expense.expense_date.isoformat(),
                "vendor": "Changed",
                "description": "x",
                "amount": "1",
            },
        )
        self.assertEqual(response.status_code, 404)
        expense.refresh_from_db()
        self.assertEqual(expense.vendor, "Cafe")

    def test_total_proofs_stay_at_ten(self):
        expense = self.submit(proofs=[receipt(f"r{i}.pdf") for i in range(9)])
        self.edit(expense, proofs=[receipt("a.pdf"), receipt("b.pdf")])
        self.assertEqual(expense.proofs.count(), 9)
        self.edit(expense, proofs=[receipt("a.pdf")])
        self.assertEqual(expense.proofs.count(), 10)


class VisibilityAndHistoryTests(ExpenseWorkflowBase):
    def test_detail_visible_to_owner_and_hr_only(self):
        expense = self.submit()
        url = reverse("expense-detail", args=[expense.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.as_user(self.hr_user)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.as_user(self.other_user)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_back_link_ignores_outside_urls(self):
        expense = self.submit()
        url = reverse("expense-detail", args=[expense.pk])
        for bad in (
            "https://evil.example/",
            "javascript:alert(1)",
            "//evil",
            "/expense/../employee/",
            "/expense/%2e%2e/employee/",
            "/expense/.%2E/employee/",
            "/expense/./../employee/",
            "/expense/\t../employee/",
            "/expense/%5c%5cevil",
        ):
            with self.subTest(next=bad):
                response = self.client.get(url, {"next": bad})
                self.assertEqual(response.context["next"], "")
        good = "/expense/review/?status=approved"
        self.as_user(self.hr_user)
        response = self.client.get(url, {"next": good})
        self.assertEqual(response.context["next"], good)

    def test_history_is_append_only(self):
        review = self.submit().reviews.get()
        review.note = "rewritten"
        with self.assertRaises(ValueError):
            review.save()
        with self.assertRaises(ValueError):
            review.delete()

    def test_log_shows_status(self):
        self.submit()
        response = self.client.get(reverse("expense-log"))
        self.assertContains(response, "Submitted")

    def test_review_menu_only_for_reviewers(self):
        from expense.sidebar import review_accessibility

        class Req:
            pass

        request = Req()
        request.user = self.hr_user
        self.assertTrue(review_accessibility(request, {}, None))
        request.user = self.other_user
        self.assertFalse(review_accessibility(request, {}, None))


class ProofRecordTests(ExpenseWorkflowBase):
    def test_proofs_added_on_edit_belong_to_the_expense(self):
        expense = self.submit()
        self.edit(expense, proofs=[receipt("extra.pdf")])
        self.assertEqual(
            sorted(
                ExpenseProof.objects.filter(expense=expense).values_list(
                    "original_name", flat=True
                )
            ),
            ["extra.pdf", "receipt.pdf"],
        )


class ReviewSafetyTests(ExpenseWorkflowBase):
    """Stale pages, odd input, failures and other companies."""

    def test_amount_that_int_cannot_read_is_a_field_error(self):
        expense = self.submit()
        for amount in ("\u00b2", "\u0663", "99999999999"):
            with self.subTest(amount=amount):
                response = self.edit(expense, amount=amount)
                self.assertEqual(response.status_code, 200)
                self.assertIn("amount", response.context["errors"])
        expense.refresh_from_db()
        self.assertEqual(expense.amount, 850)

    def test_edit_opened_before_a_rejection_does_not_resubmit(self):
        expense = self.submit()
        opened_at = expense.current_revision()
        self.decide(expense, "reject", note="Receipt is unreadable")
        response = self.edit(expense, amount="900", revision=opened_at)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Receipt is unreadable")
        expense.refresh_from_db()
        self.assertEqual((expense.status, expense.amount), (Expense.REJECTED, 850))
        # Saved again from the page that shows the note: resubmitted.
        self.edit(expense, amount="900")
        expense.refresh_from_db()
        self.assertEqual((expense.status, expense.amount), (Expense.SUBMITTED, 900))
        self.assertEqual(self.actions(expense)[-1], ExpenseReview.RESUBMITTED)

    def test_decision_from_a_page_older_than_the_last_edit_is_refused(self):
        expense = self.submit()
        shown = expense.current_revision()
        self.edit(expense, amount="900")
        self.decide(expense, "approve", revision=shown)
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.decide(expense, "approve")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.APPROVED)
        self.assertEqual(expense.reviews.last().snapshot["amount"], "900.00")

    def test_resubmission_notice_goes_to_who_rejected_it(self):
        expense = self.submit()
        self.decide(expense, "reject", note="Wrong amount")
        self.edit(expense, amount="800")
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.hr_user, verb="An expense you rejected was resubmitted."
            ).exists()
        )

    def test_failed_decision_saves_nothing_so_it_can_be_retried(self):
        from unittest import mock

        expense = self.submit()
        self.client.raise_request_exception = True
        with mock.patch(
            "expense.views.notify.send", side_effect=RuntimeError("notice failed")
        ):
            with self.assertRaises(RuntimeError):
                self.decide(expense, "approve")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.SUBMITTED)
        self.decide(expense, "approve")
        expense.refresh_from_db()
        self.assertEqual(expense.status, Expense.APPROVED)

    def test_proof_files_are_removed_when_the_submission_fails(self):
        import os
        from unittest import mock

        from django.conf import settings

        self.as_user(self.employee_user)
        self.client.raise_request_exception = True
        with mock.patch("expense.views._log", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.client.post(
                    reverse("expense-submit"),
                    {
                        "expense_date": date.today().isoformat(),
                        "vendor": "Cafe",
                        "description": "Client lunch",
                        "amount": "850",
                        "category": self.category.pk,
                        "currency": "BDT",
                        "proofs": [receipt()],
                    },
                )
        self.assertFalse(Expense.objects.exists())
        proofs_dir = os.path.join(settings.MEDIA_ROOT, "expense", "proofs")
        self.assertEqual(
            os.listdir(proofs_dir) if os.path.isdir(proofs_dir) else [], []
        )

    def test_expense_with_history_cannot_be_deleted(self):
        from django.db.models import ProtectedError

        expense = self.submit()
        with self.assertRaises(ProtectedError):
            expense.delete()

    def test_history_keeps_the_reviewer_name_after_the_account_goes(self):
        expense = self.submit()
        self.decide(expense, "approve")
        review = expense.reviews.last()
        self.assertEqual(review.actor_name, self.hr.get_full_name())
        # What deleting the account does to the row (SET_NULL).
        ExpenseReview.objects.filter(pk=review.pk).update(actor=None)
        self.as_user(self.employee_user)
        response = self.client.get(reverse("expense-detail", args=[expense.pk]))
        self.assertContains(response, self.hr.get_full_name())
        self.assertNotContains(response, "Deleted user")


class CompanyScopeTests(ExpenseWorkflowBase):
    """A review grant counts only in the company it was given for."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from django.contrib.auth.models import Group

        from base.models import CompanyGroupAssignment

        cls.home = cls.employee.employee_work_info.company_id
        cls.other_company = make_company("Other Expense Co")
        cls.outsider_user = make_user("exp-outsider")
        cls.outsider = make_employee(
            company=cls.other_company,
            email="exp-outsider@test.horilla",
            user=cls.outsider_user,
        )
        reviewers = Group.objects.create(name="Expense reviewers (scope test)")
        reviewers.permissions.add(
            *Permission.objects.filter(
                content_type__app_label="expense",
                codename__in=["view_expense", "change_expense"],
            )
        )
        cls.scoped_hr = make_user("exp-scoped-hr")
        make_employee(
            company=cls.home, email="exp-scoped-hr@test.horilla", user=cls.scoped_hr
        )
        for company in (cls.home, cls.make_third_company()):
            CompanyGroupAssignment.objects.create(
                user=cls.scoped_hr, company=company, group=reviewers
            )

    @classmethod
    def make_third_company(cls):
        # A second assigned company, so "All my companies" is available.
        return make_company("Third Expense Co")

    def login_scoped_hr(self, selected):
        self.as_user(self.scoped_hr)
        session = self.client.session
        session["selected_company"] = selected
        session.save()

    def test_reviewer_handles_only_their_companies(self):
        mine = self.submit(vendor="Mine")
        theirs = Expense.objects.create(
            employee_id=self.outsider,
            expense_date=date.today(),
            vendor="Theirs",
            description="Elsewhere",
            amount=70,
        )
        for selected in ("all", str(self.home.pk)):
            with self.subTest(selected=selected):
                self.login_scoped_hr(selected)
                queue = self.client.get(reverse("expense-review"))
                self.assertEqual(
                    [e.vendor for e in queue.context["expenses"]], ["Mine"]
                )
                log = self.client.get(reverse("expense-log"))
                self.assertNotContains(log, "Theirs")
                detail = reverse("expense-detail", args=[theirs.pk])
                self.assertEqual(self.client.get(detail).status_code, 404)
                response = self.client.post(
                    reverse("expense-decide", args=[theirs.pk]),
                    {"decision": "approve", "revision": theirs.current_revision()},
                )
                self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, Expense.SUBMITTED)
        self.login_scoped_hr(str(self.home.pk))
        self.client.post(
            reverse("expense-decide", args=[mine.pk]),
            {"decision": "approve", "revision": mine.current_revision()},
        )
        mine.refresh_from_db()
        self.assertEqual(mine.status, Expense.APPROVED)

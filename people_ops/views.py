"""
people_ops/views.py

The People Ops page: one place where an employee sees what needs them, and
HR sees what is waiting on HR, with links to each workflow.
"""

from datetime import timedelta
from urllib.parse import urlsplit

from django.contrib import messages
from django.db.models import Count, Min, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from expense.access import hr_company_scope, within_scope
from expense.models import Expense, ExpenseReview, PayoutRun, PayoutRunItem
from expense.payroll import (
    reserved_ids,
    totals_by_currency,
    visible_runs,
    waiting_for_payroll,
)
from horilla.decorators import login_required
from people_ops.models import PeopleOpsSettings

SETTINGS_PERM = "people_ops.change_peopleopssettings"


def can_edit_settings(user):
    return user.is_superuser or user.has_perm(SETTINGS_PERM)


def _employee(user):
    try:
        return user.employee_get
    except Exception:
        return None


def _my_expenses(employee):
    """What the signed-in employee should know about their own expenses."""
    if employee is None:
        return None
    mine = Expense.objects.filter(employee_id=employee)
    approved = mine.filter(status=Expense.APPROVED)
    in_payroll = approved.filter(pk__in=reserved_ids())
    waiting = approved.exclude(pk__in=in_payroll.values("pk"))
    since = timezone.localdate() - timedelta(days=90)
    # By the date the money was sent, not the day HR recorded it.
    paid = mine.filter(
        status=Expense.PAID,
        payout_items__active=True,
        payout_items__run__paid_on__gte=since,
    )
    return {
        "rejected": list(mine.filter(status=Expense.REJECTED).order_by("-id")[:5]),
        "submitted": mine.filter(status=Expense.SUBMITTED).count(),
        "approved_waiting": waiting.exclude(currency="").count(),
        # Approved before the currency was asked: held out of payroll until
        # HR send it back and the employee adds it.
        "needs_currency": waiting.filter(currency="").count(),
        "in_payroll": in_payroll.count(),
        "in_payroll_total": totals_by_currency(in_payroll),
        "paid_total_90d": totals_by_currency(paid),
    }


def _hr_queue(user):
    """What is waiting on HR, in the companies where this user may review."""
    scope = hr_company_scope(user, "change_expense")
    if scope is not None and not scope:
        return None
    to_review = within_scope(Expense.objects.filter(status=Expense.SUBMITTED), scope)
    # Waiting since it last entered the queue, not since a draft was started.
    queued = ExpenseReview.objects.filter(
        expense=OuterRef("pk"),
        action__in=[
            ExpenseReview.SUBMITTED,
            ExpenseReview.RESUBMITTED,
            ExpenseReview.UNAPPROVED,
        ],
    ).order_by("-created_at", "-id")
    review = to_review.annotate(
        queued=Coalesce(Subquery(queued.values("created_at")[:1]), "created_at")
    ).aggregate(count=Count("id"), oldest=Min("queued"))
    waiting = waiting_for_payroll(scope)
    runs = visible_runs(scope)
    today = timezone.localdate()
    # Only claims still in the run: those held or taken out were not paid.
    paid_this_month = PayoutRunItem.objects.filter(
        active=True,
        run__in=runs.filter(status=PayoutRun.PAID, paid_on__gte=today.replace(day=1)),
    )
    oldest_days = (
        (today - timezone.localtime(review["oldest"]).date()).days
        if review["oldest"]
        else None
    )
    return {
        "review_count": review["count"] or 0,
        "review_total": totals_by_currency(to_review),
        "review_oldest_days": oldest_days,
        "payroll_count": waiting.count(),
        "payroll_total": totals_by_currency(waiting),
        "open_runs": list(runs.filter(status=PayoutRun.PREPARED).order_by("id")),
        "paid_this_month": totals_by_currency(paid_this_month),
    }


@login_required
def overview(request):
    settings = PeopleOpsSettings.load()
    employee = _employee(request.user)
    hr = (
        _hr_queue(request.user)
        if request.user.has_perm("expense.change_expense")
        else None
    )
    return render(
        request,
        "people_ops/overview.html",
        {
            "first_name": getattr(employee, "employee_first_name", "")
            or request.user.get_username(),
            "mine": _my_expenses(employee),
            "hr": hr,
            "insurance_url": settings.insurance_portal_url,
            "settings": settings,
            "can_edit_settings": can_edit_settings(request.user),
            "today": timezone.localdate(),
        },
    )


@login_required
def insurance(request):
    """Send the employee to the insurance claims dashboard HR set up."""
    url = PeopleOpsSettings.load().insurance_portal_url
    if not url:
        raise Http404
    return redirect(url)


@login_required
@require_POST
def save_settings(request):
    if not can_edit_settings(request.user):
        raise Http404
    url = (request.POST.get("insurance_portal_url") or "").strip()
    if url:
        try:
            parts = urlsplit(url)
        except ValueError:  # e.g. an unmatched "[" in the host
            parts = None
        if (
            parts is None
            or parts.scheme != "https"
            or not parts.netloc
            or len(url) > 200
        ):
            messages.error(
                request, _("Enter a full https:// link of up to 200 characters.")
            )
            return redirect("people-ops")
    settings = PeopleOpsSettings.load()
    settings.insurance_portal_url = url
    employee = _employee(request.user)
    settings.updated_by_name = (
        employee.get_full_name() if employee else request.user.get_username()
    )[:150]
    settings.save()
    messages.success(
        request,
        (
            _("Insurance portal link saved.")
            if url
            else _("Insurance portal link removed.")
        ),
    )
    return redirect("people-ops")

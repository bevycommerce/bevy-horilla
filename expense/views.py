"""
expense/views.py
"""

import os
from datetime import date, timedelta

from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST

from expense.models import Expense, ExpenseProof, ExpenseReview
from horilla.decorators import login_required, permission_required
from notifications.signals import notify

MAX_FILES = 10
MAX_FILE_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".txt",
    ".rtf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".xls",
    ".xlsx",
    ".csv",
    ".ods",
}
REVIEW_PERM = "expense.change_expense"
REVIEW_NOTE_MAX = 500


def _get_employee(request):
    try:
        return request.user.employee_get
    except Exception:
        return None


def _can_view_all(user):
    """HR who see every employee's expenses (the Expense Log rule)."""
    return (
        user.is_superuser
        or user.has_perm("expense.view_expense")
        or user.has_perm(REVIEW_PERM)
    )


def _visible_expense(request, expense_id):
    """The expense if this user may open it, else 404 (same as a missing id)."""
    expense = (
        Expense.objects.select_related("employee_id").filter(pk=expense_id).first()
    )
    if expense is None:
        raise Http404
    employee = _get_employee(request)
    if not (_can_view_all(request.user) or expense.employee_id == employee):
        raise Http404
    return expense


def _safe_next(url):
    """Only a path inside the expense pages may be used to send people back."""
    url = url or ""
    if url.startswith("/expense/") and "//" not in url and "\\" not in url:
        return url
    return ""


def _log(expense, action, user, note=""):
    ExpenseReview.objects.create(
        expense=expense,
        action=action,
        actor=user,
        note=note,
        snapshot=expense.snapshot(),
    )


def _read_form(request, existing_proofs=0):
    """
    Read and check the expense fields and new proof files.

    ``existing_proofs`` is how many proofs the expense already has: a new
    expense needs at least one file, an edited one may add none, and the total
    stays at 10 or fewer.
    """
    values = {
        "expense_date": (request.POST.get("expense_date") or "").strip(),
        "vendor": (request.POST.get("vendor") or "").strip(),
        # the description box sends line breaks as CRLF: count them as one character
        "description": (request.POST.get("description") or "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip(),
        "amount": (request.POST.get("amount") or "").strip(),
    }
    files = request.FILES.getlist("proofs")
    errors = {}

    parsed_date = None
    try:
        parsed_date = date.fromisoformat(values["expense_date"])
    except ValueError:
        errors["expense_date"] = _("Enter a valid date.")

    if not values["vendor"]:
        errors["vendor"] = _("This field is required.")
    elif len(values["vendor"]) > 150:
        errors["vendor"] = _("Maximum 150 characters.")

    if not values["description"]:
        errors["description"] = _("This field is required.")
    elif len(values["description"]) > 500:
        errors["description"] = _("Maximum 500 characters.")

    amount = None
    if not values["amount"].isdigit() or int(values["amount"]) <= 0:
        errors["amount"] = _("Enter a whole number greater than zero, no decimals.")
    else:
        amount = int(values["amount"])

    if not files and not existing_proofs:
        errors["proofs"] = _("Upload at least one proof of purchase.")
    elif len(files) + existing_proofs > MAX_FILES:
        errors["proofs"] = _("You can upload up to 10 files.")
    else:
        for item in files:
            ext = os.path.splitext(item.name)[1].lower()
            if ext not in ALLOWED_EXTENSIONS:
                errors["proofs"] = _(
                    "%(name)s is not a supported file type. Use PDF, document, image or spreadsheet."
                ) % {"name": item.name}
                break
            if item.size > MAX_FILE_BYTES:
                errors["proofs"] = _("%(name)s is larger than 10 MB.") % {
                    "name": item.name
                }
                break

    cleaned = {
        "expense_date": parsed_date,
        "vendor": values["vendor"],
        "description": values["description"],
        "amount": amount,
    }
    return values, errors, cleaned, files


def _save_proofs(expense, files):
    for item in files:
        ExpenseProof.objects.create(
            expense=expense, file=item, original_name=item.name[:255]
        )


@login_required
def expense_submit(request):
    """
    Expense submission form
    """
    employee = _get_employee(request)
    values = {}
    errors = {}

    if request.method == "POST":
        values, errors, cleaned, files = _read_form(request)
        if employee is None:
            errors["general"] = _("Your employee profile is missing.")

        if not errors:
            with transaction.atomic():
                expense = Expense.objects.create(
                    employee_id=employee, status=Expense.SUBMITTED, **cleaned
                )
                _save_proofs(expense, files)
                _log(expense, ExpenseReview.SUBMITTED, request.user)
            messages.success(request, _("Expense submitted."))
            return redirect("expense-log")

    return render(
        request,
        "expense/expense_form.html",
        {
            "values": values,
            "errors": errors,
            "today": date.today().isoformat(),
            "max_new_files": MAX_FILES,
        },
    )


@login_required
def expense_edit(request, expense_id):
    """
    The employee changes their own expense while it is submitted or rejected.
    Saving a rejected expense sends it back to HR.
    """
    expense = _visible_expense(request, expense_id)
    if expense.employee_id != _get_employee(request):
        raise Http404
    if not expense.is_editable:
        messages.info(request, _("This expense can no longer be changed."))
        return redirect("expense-detail", expense_id=expense.pk)

    values = {
        "expense_date": expense.expense_date.isoformat(),
        "vendor": expense.vendor,
        "description": expense.description,
        "amount": expense.amount,
    }
    errors = {}
    existing_proofs = list(expense.proofs.all())
    if request.method == "POST":
        values, errors, cleaned, files = _read_form(
            request, existing_proofs=len(existing_proofs)
        )
        if not errors:
            with transaction.atomic():
                # Lock the row and check again: HR may have decided meanwhile.
                locked = Expense.objects.select_for_update().get(pk=expense.pk)
                if not locked.is_editable:
                    messages.info(
                        request, _("This expense was reviewed before your change.")
                    )
                    return redirect("expense-detail", expense_id=expense.pk)
                was_rejected = locked.status == Expense.REJECTED
                for field, value in cleaned.items():
                    setattr(locked, field, value)
                locked.status = Expense.SUBMITTED
                locked.save()
                _save_proofs(locked, files)
                _log(
                    locked,
                    (
                        ExpenseReview.RESUBMITTED
                        if was_rejected
                        else ExpenseReview.EDITED
                    ),
                    request.user,
                )
            if was_rejected:
                _notify_reviewer_of_resubmission(request, locked)
                messages.success(request, _("Expense resubmitted for review."))
            else:
                messages.success(request, _("Expense updated."))
            return redirect("expense-detail", expense_id=expense.pk)

    return render(
        request,
        "expense/expense_form.html",
        {
            "values": values,
            "errors": errors,
            "today": date.today().isoformat(),
            "expense": expense,
            "existing_proofs": existing_proofs,
            "max_new_files": MAX_FILES - len(existing_proofs),
            "last_rejection": expense.reviews.filter(
                action=ExpenseReview.REJECTED
            ).last(),
        },
    )


def _notify_reviewer_of_resubmission(request, expense):
    """Tell the HR person who rejected it that the expense is back."""
    rejection = expense.reviews.filter(action=ExpenseReview.REJECTED).last()
    if rejection is None or rejection.actor_id is None:
        return
    notify.send(
        request.user.employee_get,
        recipient=rejection.actor,
        verb=gettext_noop("An expense you rejected was resubmitted."),
        redirect=reverse("expense-detail", args=[expense.pk]),
        icon="information",
    )


@login_required
def expense_detail(request, expense_id):
    """
    One expense with its proofs and full review history.
    """
    expense = _visible_expense(request, expense_id)
    is_owner = expense.employee_id == _get_employee(request)
    can_review = request.user.has_perm(REVIEW_PERM)
    return render(
        request,
        "expense/expense_detail.html",
        {
            "expense": expense,
            "proofs": list(expense.proofs.all()),
            "reviews": list(expense.reviews.select_related("actor")),
            "can_edit": is_owner and expense.is_editable,
            "can_decide": (
                can_review
                and expense.status == Expense.SUBMITTED
                and (not is_owner or request.user.is_superuser)
            ),
            "own_expense_pending": (
                can_review
                and is_owner
                and not request.user.is_superuser
                and expense.status == Expense.SUBMITTED
            ),
            "next": _safe_next(request.GET.get("next")),
        },
    )


@login_required
@permission_required(REVIEW_PERM)
def expense_review(request):
    """
    HR review queue. Shows submitted expenses by default; the tabs show the
    other states. Legacy expenses are not part of the review workflow.
    """
    status = request.GET.get("status", Expense.SUBMITTED)
    tabs = [
        (Expense.SUBMITTED, _("To review")),
        (Expense.APPROVED, _("Approved")),
        (Expense.REJECTED, _("Rejected")),
    ]
    if status not in {key for key, _label in tabs}:
        status = Expense.SUBMITTED
    expenses = (
        Expense.objects.filter(status=status)
        .select_related("employee_id")
        .prefetch_related("proofs")
        .order_by("created_at", "id")
    )
    counts = {key: Expense.objects.filter(status=key).count() for key, _label in tabs}
    me = _get_employee(request)
    total = expenses.aggregate(total=Sum("amount"))["total"] or 0
    expenses = list(expenses)
    for expense in expenses:
        # Nobody but a superuser decides their own expense.
        expense.can_quick_approve = status == Expense.SUBMITTED and (
            expense.employee_id != me or request.user.is_superuser
        )
    return render(
        request,
        "expense/expense_review.html",
        {
            "expenses": expenses,
            "status": status,
            "tabs": [(key, label, counts[key]) for key, label in tabs],
            "total": total,
        },
    )


@login_required
@permission_required(REVIEW_PERM)
@require_POST
def expense_decide(request, expense_id):
    """
    HR approves an expense, or rejects it with a note the employee will see.
    """
    decision = request.POST.get("decision")
    note = (request.POST.get("note") or "").replace("\r\n", "\n").strip()
    next_url = _safe_next(request.POST.get("next"))
    back = (
        redirect(next_url)
        if next_url
        else redirect("expense-detail", expense_id=expense_id)
    )

    if decision not in ("approve", "reject"):
        messages.error(request, _("Choose approve or reject."))
        return back
    if decision == "reject" and not note:
        messages.error(request, _("Write a note so the employee knows what to fix."))
        return redirect("expense-detail", expense_id=expense_id)
    if len(note) > REVIEW_NOTE_MAX:
        messages.error(request, _("Keep the note to 500 characters or fewer."))
        return redirect("expense-detail", expense_id=expense_id)

    with transaction.atomic():
        expense = (
            Expense.objects.select_for_update()
            .select_related("employee_id")
            .filter(pk=expense_id)
            .first()
        )
        if expense is None:
            raise Http404
        if expense.status != Expense.SUBMITTED:
            messages.info(request, _("This expense was already reviewed."))
            return back
        if (
            expense.employee_id == _get_employee(request)
            and not request.user.is_superuser
        ):
            messages.error(request, _("Someone else must review your own expense."))
            return back
        approved = decision == "approve"
        expense.status = Expense.APPROVED if approved else Expense.REJECTED
        expense.save(update_fields=["status"])
        _log(
            expense,
            ExpenseReview.APPROVED if approved else ExpenseReview.REJECTED,
            request.user,
            note,
        )

    recipient = expense.employee_id.employee_user_id
    if recipient is not None:
        notify.send(
            request.user.employee_get,
            recipient=recipient,
            verb=(
                gettext_noop("Your expense was approved.")
                if approved
                else gettext_noop("Your expense was rejected. See the note to fix it.")
            ),
            redirect=reverse("expense-detail", args=[expense.pk]),
            icon="checkmark" if approved else "close",
        )
    messages.success(
        request, _("Expense approved.") if approved else _("Expense rejected.")
    )
    return back


@login_required
def expense_log(request):
    """
    Expense log. Users with the view expense permission see every employee,
    everyone else sees only their own expenses.
    """
    today = date.today()

    def read_date(name, default):
        try:
            return date.fromisoformat(request.GET.get(name, ""))
        except ValueError:
            return default

    date_from = read_date("from", today.replace(day=1))
    next_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    date_to = read_date("to", next_month - timedelta(days=1))

    expenses = (
        Expense.objects.filter(expense_date__range=(date_from, date_to))
        .select_related("employee_id")
        .prefetch_related("proofs")
    )
    can_view_all = request.user.is_superuser or request.user.has_perm(
        "expense.view_expense"
    )
    if not can_view_all:
        employee = _get_employee(request)
        expenses = (
            expenses.filter(employee_id=employee) if employee else expenses.none()
        )

    total = expenses.aggregate(total=Sum("amount"))["total"] or 0
    rows = []
    for item in expenses.order_by("-expense_date", "-id"):
        get_name = getattr(item.employee_id, "get_full_name", None)
        rows.append(
            {
                "id": item.pk,
                "employee": get_name() if callable(get_name) else str(item.employee_id),
                "expense_date": item.expense_date,
                "vendor": item.vendor,
                "description": item.description,
                "amount": item.amount,
                "proofs": list(item.proofs.all()),
                "created_at": item.created_at,
                "status": item.status,
                "status_label": item.get_status_display(),
            }
        )

    return render(
        request,
        "expense/expense_log.html",
        {
            "rows": rows,
            "total": total,
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "can_view_all": can_view_all,
        },
    )

"""
expense/views.py
"""

import logging
import os
import posixpath
import re
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlsplit

from django.contrib import messages
from django.db import transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST

from expense.access import hr_company_scope, within_scope
from expense.models import (
    Expense,
    ExpenseCategory,
    ExpenseProof,
    ExpenseReview,
    PayoutRun,
    PayoutRunItem,
)
from expense.payroll import (
    active_payout,
    open_run,
    sync_to_sheet,
    totals_by_currency,
    visible_runs,
)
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
# Largest value the amount column (12 digits, 2 after the point) holds.
MAX_AMOUNT = Decimal("9999999999.99")

logger = logging.getLogger(__name__)


def _same_claims():
    """
    Other claims of the same employee for the same date, amount and currency:
    a hint for HR that one bill may have been submitted twice. Drafts are the
    employee's own, so HR never sees them here.
    """
    return (
        Expense.objects.filter(
            employee_id=OuterRef("employee_id"),
            expense_date=OuterRef("expense_date"),
            amount=OuterRef("amount"),
            currency=OuterRef("currency"),
        )
        .exclude(pk=OuterRef("pk"))
        .exclude(status=Expense.DRAFT)
    )


def _get_employee(request):
    try:
        return request.user.employee_get
    except Exception:
        return None


def _in_scope(expense_id, scope):
    """True if the expense belongs to a company in ``scope``."""
    return within_scope(Expense.objects.filter(pk=expense_id), scope).exists()


def _can_review(user, expense):
    """The user holds the review permission in the expense owner's company."""
    return _in_scope(expense.pk, hr_company_scope(user, "change_expense"))


def _visible_expense(request, expense_id):
    """The expense if this user may open it, else 404 (same as a missing id)."""
    expense = (
        Expense.objects.select_related("employee_id").filter(pk=expense_id).first()
    )
    if expense is None:
        raise Http404
    if expense.employee_id == _get_employee(request):
        return expense
    if expense.status == Expense.DRAFT:
        # A draft is the employee's own until it is submitted.
        raise Http404
    scope = hr_company_scope(request.user, "view_expense", "change_expense")
    if not _in_scope(expense.pk, scope):
        raise Http404
    return expense


def _safe_next(url):
    """
    Only a page inside the expense module may be used to send people back.
    The path is checked as the browser will read it: decoded, with no "." or
    ".." step that could climb out of /expense/.
    """
    url = url or ""
    if not url.isprintable():
        return ""
    parts = urlsplit(url)
    path = unquote(parts.path)
    if (
        parts.scheme
        or parts.netloc
        or not path.startswith("/expense/")
        or "//" in path
        or "\\" in path
        or posixpath.normpath(path).rstrip("/") != path.rstrip("/")
    ):
        return ""
    return url


def _log(expense, action, user, note=""):
    employee = getattr(user, "employee_get", None)
    ExpenseReview.objects.create(
        expense=expense,
        action=action,
        actor=user,
        actor_name=(employee.get_full_name() if employee else user.get_username())[
            :150
        ],
        note=note,
        snapshot=expense.snapshot(),
    )


def _read_form(request, existing_proofs=0, need_proof=True):
    """
    Read and check the expense fields and new proof files.

    ``existing_proofs`` is how many proofs the expense already has: an expense
    sent for review needs at least one file in total (``need_proof``; a draft
    may have none yet), and the total stays at 10 or fewer.
    """
    values = {
        "category": (request.POST.get("category") or "").strip(),
        "currency": (request.POST.get("currency") or "").strip(),
        "plan": (request.POST.get("plan") or "").strip(),
        "billing_cycle": (request.POST.get("billing_cycle") or "").strip(),
        "reference": (request.POST.get("reference") or "").strip(),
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

    category = None
    # Plain ASCII digits only: "²" passes isdigit() but int() refuses it, and
    # a huge number would overflow the database id.
    raw = values["category"]
    if raw.isascii() and raw.isdigit() and len(raw) <= 9:
        category = ExpenseCategory.objects.filter(pk=int(raw), is_active=True).first()
    if category is None:
        errors["category"] = _("Choose a category.")

    parsed_date = None
    try:
        parsed_date = date.fromisoformat(values["expense_date"])
    except ValueError:
        errors["expense_date"] = _("Enter a valid date.")
    else:
        if parsed_date > timezone.localdate():
            errors["expense_date"] = _("The date cannot be in the future.")

    if not values["vendor"]:
        errors["vendor"] = _("This field is required.")
    elif len(values["vendor"]) > 150:
        errors["vendor"] = _("Maximum 150 characters.")

    if not values["description"]:
        errors["description"] = _("This field is required.")
    elif len(values["description"]) > 500:
        errors["description"] = _("Maximum 500 characters.")

    # Only ASCII digits with up to two decimals: Decimal() would also accept
    # forms such as "1e3" or other scripts' digits.
    amount = None
    if not re.fullmatch(r"[0-9]+(\.[0-9]{1,2})?", values["amount"]):
        errors["amount"] = _(
            "Enter an amount greater than zero, with up to 2 decimals."
        )
    else:
        try:
            amount = Decimal(values["amount"]).quantize(Decimal("0.01"))
        except InvalidOperation:
            amount = None
        if amount is None or amount <= 0:
            errors["amount"] = _(
                "Enter an amount greater than zero, with up to 2 decimals."
            )
            amount = None
        elif amount > MAX_AMOUNT:
            errors["amount"] = _("This amount is too large.")
            amount = None

    if values["currency"] not in dict(Expense.CURRENCY_CHOICES):
        errors["currency"] = _("Choose the currency you paid in.")

    is_subscription = (
        category is not None and category.kind == ExpenseCategory.SUBSCRIPTION
    )
    if not is_subscription:
        values["plan"] = values["billing_cycle"] = ""
    elif values["billing_cycle"] not in dict(Expense.BILLING_CHOICES):
        errors["billing_cycle"] = _("Choose how often it is billed.")
    if len(values["plan"]) > 80:
        errors["plan"] = _("Maximum 80 characters.")
    if len(values["reference"]) > 200:
        errors["reference"] = _("Maximum 200 characters.")

    if need_proof and not files and not existing_proofs:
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
        "category": category,
        "expense_date": parsed_date,
        "vendor": values["vendor"],
        "description": values["description"],
        "amount": amount,
        "currency": values["currency"],
        "plan": values["plan"],
        "billing_cycle": values["billing_cycle"],
        "reference": values["reference"],
    }
    return values, errors, cleaned, files


BILL_NOT_SAVED = _(
    "The bill could not be saved, so nothing was sent. Try again in a few "
    "minutes. If it keeps failing, tell HR."
)


@contextmanager
def _atomic_with_proofs():
    """
    A transaction that also removes the proof files it stored if it rolls
    back. Files are written to storage before their rows, so a failure later
    in the transaction would otherwise leave files no proof points to.
    """
    stored = []
    try:
        with transaction.atomic():
            yield stored
    except Exception:
        storage = ExpenseProof._meta.get_field("file").storage
        for name in stored:
            try:
                storage.delete(name)
            except Exception:
                logger.exception("Could not remove expense proof file %s", name)
        raise


def _save_proofs(expense, files, stored):
    """Save the new proof files, recording each stored name in ``stored``."""
    for item in files:
        proof = ExpenseProof(expense=expense, original_name=item.name[:255])
        proof.file.save(item.name, item, save=False)
        stored.append(proof.file.name)
        proof.save()


def _wants_draft(request):
    return request.POST.get("action") == "draft"


def _form_context(values, errors, **extra):
    """What the expense form needs besides the expense itself."""
    return {
        "values": values,
        "errors": errors,
        "today": timezone.localdate().isoformat(),
        "categories": list(ExpenseCategory.objects.filter(is_active=True)),
        "subscription_kind": ExpenseCategory.SUBSCRIPTION,
        "currencies": Expense.CURRENCY_CHOICES,
        "billing_choices": Expense.BILLING_CHOICES,
        **extra,
    }


@login_required
def expense_submit(request):
    """
    Expense submission form. "Save draft" keeps it private to the employee;
    "Submit for review" sends it to HR.
    """
    employee = _get_employee(request)
    values = {}
    errors = {}

    if request.method == "POST":
        draft = _wants_draft(request)
        values, errors, cleaned, files = _read_form(request, need_proof=not draft)
        if employee is None:
            errors["general"] = _("Your employee profile is missing.")

        if not errors:
            try:
                with _atomic_with_proofs() as stored:
                    expense = Expense.objects.create(
                        employee_id=employee,
                        status=Expense.DRAFT if draft else Expense.SUBMITTED,
                        **cleaned,
                    )
                    _save_proofs(expense, files, stored)
                    if not draft:
                        _log(expense, ExpenseReview.SUBMITTED, request.user)
            except OSError:
                # The file storage refused the bill (e.g. a folder the app
                # cannot write to). Nothing was saved; say so on the form.
                logger.exception("Could not store an expense bill")
                errors["general"] = BILL_NOT_SAVED
        if not errors:
            if draft:
                messages.success(request, _("Draft saved. Only you can see it."))
            else:
                messages.success(request, _("Expense submitted."))
            return redirect("expense-mine")

    return render(
        request,
        "expense/expense_form.html",
        _form_context(values, errors, max_new_files=MAX_FILES),
    )


@login_required
def expense_edit(request, expense_id):
    """
    The employee changes their own expense while it is a draft, submitted or
    rejected. A draft can be saved again or submitted; saving a rejected
    expense sends it back to HR.
    """
    expense = _visible_expense(request, expense_id)
    if expense.employee_id != _get_employee(request):
        raise Http404
    if not expense.is_editable:
        messages.info(request, _("This expense can no longer be changed."))
        return redirect("expense-detail", expense_id=expense.pk)

    values = {
        "category": str(expense.category_id or ""),
        "currency": expense.currency,
        "plan": expense.plan,
        "billing_cycle": expense.billing_cycle,
        "reference": expense.reference,
        "expense_date": expense.expense_date.isoformat(),
        "vendor": expense.vendor,
        "description": expense.description,
        "amount": expense.amount,
    }
    errors = {}
    keep_draft = False
    if request.method == "POST":
        keep_draft = expense.status == Expense.DRAFT and _wants_draft(request)
        values, errors, cleaned, files = _read_form(
            request, existing_proofs=expense.proofs.count(), need_proof=not keep_draft
        )
        if not errors:
            try:
                with _atomic_with_proofs() as stored:
                    # Lock the row and check again: HR may have acted meanwhile.
                    locked = Expense.objects.select_for_update().get(pk=expense.pk)
                    if not locked.is_editable:
                        messages.info(
                            request, _("This expense was reviewed before your change.")
                        )
                        return redirect("expense-detail", expense_id=expense.pk)
                    if str(locked.current_revision()) != request.POST.get("revision"):
                        # The form was opened before a later edit or a rejection.
                        # Show the expense as it is now, with any new note.
                        errors["general"] = _(
                            "This expense changed while you were editing it. Check "
                            "it below, then save again. Attach any new files again."
                        )
                    elif locked.proofs.count() + len(files) > MAX_FILES:
                        errors["proofs"] = _("You can upload up to 10 files.")
                    else:
                        was_draft = locked.status == Expense.DRAFT
                        rejection = (
                            locked.reviews.filter(action=ExpenseReview.REJECTED).last()
                            if locked.status == Expense.REJECTED
                            else None
                        )
                        for field, value in cleaned.items():
                            setattr(locked, field, value)
                        locked.status = (
                            Expense.DRAFT if keep_draft else Expense.SUBMITTED
                        )
                        locked.save()
                        _save_proofs(locked, files, stored)
                        # A draft has no review history until it is submitted.
                        if was_draft and not keep_draft:
                            _log(locked, ExpenseReview.SUBMITTED, request.user)
                        elif not was_draft:
                            _log(
                                locked,
                                (
                                    ExpenseReview.RESUBMITTED
                                    if rejection
                                    else ExpenseReview.EDITED
                                ),
                                request.user,
                            )
                        if rejection:
                            _notify_reviewer_of_resubmission(request, locked, rejection)
            except OSError:
                logger.exception("Could not store an expense bill")
                errors["general"] = BILL_NOT_SAVED
            if not errors:
                if keep_draft:
                    messages.success(request, _("Draft saved. Only you can see it."))
                    return redirect("expense-mine")
                if was_draft:
                    message = _("Expense submitted.")
                elif rejection:
                    message = _("Expense resubmitted for review.")
                else:
                    message = _("Expense updated.")
                messages.success(request, message)
                return redirect("expense-detail", expense_id=expense.pk)
            expense.refresh_from_db()

    existing_proofs = list(expense.proofs.all())
    return render(
        request,
        "expense/expense_form.html",
        _form_context(
            values,
            errors,
            expense=expense,
            revision=expense.current_revision(),
            existing_proofs=existing_proofs,
            max_new_files=MAX_FILES - len(existing_proofs),
            last_rejection=expense.reviews.filter(action=ExpenseReview.REJECTED).last(),
        ),
    )


def _notify_reviewer_of_resubmission(request, expense, rejection):
    """Tell the HR person who rejected it that the expense is back."""
    if rejection.actor_id is None:
        return
    notify.send(
        request.user.employee_get,
        recipient=rejection.actor,
        verb=gettext_noop("An expense you rejected was resubmitted."),
        redirect=reverse("expense-detail", args=[expense.pk]),
        icon="information",
    )


@login_required
def expense_mine(request):
    """
    The employee's own expenses, drafts included, with search and a status
    filter.
    """
    employee = _get_employee(request)
    expenses = (
        Expense.objects.filter(employee_id=employee)
        if employee
        else Expense.objects.none()
    )
    query = (request.GET.get("q") or "").strip()[:100]
    status = request.GET.get("status") or ""
    if status in dict(Expense.STATUS_CHOICES):
        expenses = expenses.filter(status=status)
    else:
        status = ""
    if query:
        match = (
            Q(vendor__icontains=query)
            | Q(description__icontains=query)
            | Q(category__name__icontains=query)
        )
        claim = re.fullmatch(r"(?i)(?:exp-?)?0*([0-9]{1,9})", query)
        if claim:
            match |= Q(pk=int(claim.group(1)))
        expenses = expenses.filter(match)
    expenses = list(expenses.select_related("category").order_by("-created_at", "-id"))
    return render(
        request,
        "expense/my_expenses.html",
        {
            "expenses": expenses,
            "query": query,
            "status": status,
            "status_choices": Expense.STATUS_CHOICES,
        },
    )


@login_required
@require_POST
def expense_delete_draft(request, expense_id):
    """The employee deletes their own draft, with its files."""
    employee = _get_employee(request)
    with transaction.atomic():
        expense = (
            Expense.objects.select_for_update()
            .filter(pk=expense_id, employee_id=employee, status=Expense.DRAFT)
            .first()
            if employee
            else None
        )
        if expense is None:
            raise Http404
        names = [proof.file.name for proof in expense.proofs.all()]
        expense.delete()
    storage = ExpenseProof._meta.get_field("file").storage
    for name in names:
        try:
            storage.delete(name)
        except Exception:
            logger.exception("Could not remove expense proof file %s", name)
    messages.success(request, _("Draft deleted."))
    return redirect("expense-mine")


@login_required
def expense_detail(request, expense_id):
    """
    One expense with its proofs and full review history.
    """
    expense = _visible_expense(request, expense_id)
    is_owner = expense.employee_id == _get_employee(request)
    can_review = _can_review(request.user, expense)
    return render(
        request,
        "expense/expense_detail.html",
        {
            "expense": expense,
            "is_owner": is_owner,
            "proofs": list(expense.proofs.all()),
            "reviews": list(expense.reviews.select_related("actor")),
            "can_edit": is_owner and expense.is_editable,
            "can_undo": (
                can_review
                and expense.status == Expense.APPROVED
                and not expense.approved_without_currency
                and (not is_owner or request.user.is_superuser)
            ),
            "can_decide": (
                can_review
                and (
                    expense.status == Expense.SUBMITTED
                    or expense.approved_without_currency
                )
                and (not is_owner or request.user.is_superuser)
            ),
            "own_expense_pending": (
                can_review
                and is_owner
                and not request.user.is_superuser
                and expense.status == Expense.SUBMITTED
            ),
            "revision": expense.current_revision(),
            "next": _safe_next(request.GET.get("next")),
            "payout_run": active_payout(expense),
            "can_open_run": can_review,
            "same_claims": (
                list(
                    Expense.objects.filter(
                        employee_id=expense.employee_id,
                        expense_date=expense.expense_date,
                        amount=expense.amount,
                        currency=expense.currency,
                    )
                    .exclude(pk=expense.pk)
                    .exclude(status=Expense.DRAFT)
                    .order_by("id")
                )
                if can_review
                else []
            ),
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
        (Expense.PAID, _("Paid")),
    ]
    if status not in {key for key, _label in tabs}:
        status = Expense.SUBMITTED
    # Only expenses of employees in companies where this user may review.
    in_scope = within_scope(
        Expense.objects.all(), hr_company_scope(request.user, "change_expense")
    )
    counts = {key: in_scope.filter(status=key).count() for key, _label in tabs}
    expenses = in_scope.filter(status=status)
    totals = totals_by_currency(expenses)
    expenses = list(
        expenses.select_related("employee_id", "category")
        .prefetch_related("proofs")
        .annotate(
            revision=Max("reviews__id"), possible_duplicate=Exists(_same_claims())
        )
        .order_by("created_at", "id")
    )
    me = _get_employee(request)
    for expense in expenses:
        # Nobody but a superuser decides their own expense.
        expense.can_quick_approve = (
            status == Expense.SUBMITTED
            and expense.currency
            and (expense.employee_id != me or request.user.is_superuser)
        )
    return render(
        request,
        "expense/expense_review.html",
        {
            "expenses": expenses,
            "status": status,
            "tabs": [(key, label, counts[key]) for key, label in tabs],
            "totals": totals,
        },
    )


@login_required
@permission_required(REVIEW_PERM)
@require_POST
def expense_decide(request, expense_id):
    """
    HR approves an expense, or rejects it with a note the employee will see.
    "undo" takes back an approval made by mistake, before it is paid: the
    expense goes back to review and leaves any open payroll run.
    """
    decision = request.POST.get("decision")
    note = (request.POST.get("note") or "").replace("\r\n", "\n").strip()
    next_url = _safe_next(request.POST.get("next"))
    back = (
        redirect(next_url)
        if next_url
        else redirect("expense-detail", expense_id=expense_id)
    )

    if decision not in ("approve", "reject", "undo"):
        messages.error(request, _("Choose approve or reject."))
        return back
    if decision == "reject" and not note:
        messages.error(request, _("Write a note so the employee knows what to fix."))
        return redirect("expense-detail", expense_id=expense_id)
    if decision == "undo" and not note:
        messages.error(request, _("Write why the approval is undone."))
        return redirect("expense-detail", expense_id=expense_id)
    if decision == "undo" and len(note) <= REVIEW_NOTE_MAX:
        return _undo_approval(request, expense_id, note, back)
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
        # Only in a company where this user holds the review permission.
        if expense is None or not _can_review(request.user, expense):
            raise Http404
        # An expense approved before the currency was asked cannot be paid
        # until the employee adds it, so HR may still send it back.
        if expense.status != Expense.SUBMITTED and not (
            expense.approved_without_currency and decision == "reject"
        ):
            messages.info(request, _("This expense was already reviewed."))
            return back
        if decision == "approve" and not expense.currency:
            messages.error(
                request,
                _("No currency is recorded. Reject it with a note asking for it."),
            )
            return redirect("expense-detail", expense_id=expense_id)
        if str(expense.current_revision()) != request.POST.get("revision"):
            # The employee changed it after this page was opened.
            messages.warning(
                request,
                _("This expense changed since you opened it. Check it, then decide."),
            )
            return redirect("expense-detail", expense_id=expense_id)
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
        # In the same transaction: the decision and its notice are saved
        # together, or neither is and HR can simply try again.
        recipient = expense.employee_id.employee_user_id
        if recipient is not None:
            notify.send(
                request.user.employee_get,
                recipient=recipient,
                verb=(
                    gettext_noop("Your expense was approved.")
                    if approved
                    else gettext_noop(
                        "Your expense was rejected. See the note to fix it."
                    )
                ),
                redirect=reverse("expense-detail", args=[expense.pk]),
                icon="checkmark" if approved else "close",
            )
    messages.success(
        request, _("Expense approved.") if approved else _("Expense rejected.")
    )
    current = open_run() if approved else None
    if current is not None:
        # A payroll run is already open: it does not take this claim by itself.
        # Only a run this HR can open is named; another company's is not.
        scope = hr_company_scope(request.user, "change_expense")
        if visible_runs(scope).filter(pk=current.pk).exists():
            messages.info(
                request,
                _(
                    "Payroll run %(code)s is open. Open it and use Add to this "
                    "run, or this claim waits for the next run."
                )
                % {"code": current.code},
            )
        else:
            messages.info(
                request,
                _("A payroll run is open. This claim waits for the next run."),
            )
    return back


def _undo_approval(request, expense_id, note, back):
    """
    Take back an approval made by mistake: the expense goes back to review and
    leaves any open payroll run. A paid expense stays paid.
    """

    def open_run_id():
        return (
            PayoutRunItem.objects.filter(
                expense_id=expense_id, active=True, run__status=PayoutRun.PREPARED
            )
            .values_list("run_id", flat=True)
            .first()
        )

    seen = open_run_id()
    with transaction.atomic():
        # The run is locked before the expense, in the order Mark as paid
        # locks them, so the two wait for each other instead of deadlocking.
        run = (
            PayoutRun.objects.select_for_update()
            .filter(pk=seen, status=PayoutRun.PREPARED)
            .first()
            if seen
            else None
        )
        expense = (
            Expense.objects.select_for_update()
            .select_related("employee_id")
            .filter(pk=expense_id)
            .first()
        )
        if expense is None or not _can_review(request.user, expense):
            raise Http404
        if expense.status != Expense.APPROVED or expense.approved_without_currency:
            messages.info(
                request,
                (
                    _("This expense is already paid, so its approval stays.")
                    if expense.status == Expense.PAID
                    else _("This expense is not approved.")
                ),
            )
            return back
        if str(expense.current_revision()) != request.POST.get("revision"):
            messages.warning(
                request,
                _("This expense changed since you opened it. Check it, then decide."),
            )
            return redirect("expense-detail", expense_id=expense_id)
        if (
            expense.employee_id == _get_employee(request)
            and not request.user.is_superuser
        ):
            messages.error(request, _("Someone else must review your own expense."))
            return back
        if open_run_id() != (run.pk if run else None):
            messages.warning(
                request, _("Payroll changed this expense just now. Try again.")
            )
            return redirect("expense-detail", expense_id=expense_id)
        if run is not None:
            run.items.filter(expense=expense, active=True).update(active=False)
        expense.status = Expense.SUBMITTED
        expense.save(update_fields=["status"])
        _log(expense, ExpenseReview.UNAPPROVED, request.user, note)
        recipient = expense.employee_id.employee_user_id
        if recipient is not None:
            notify.send(
                request.user.employee_get,
                recipient=recipient,
                verb=gettext_noop(
                    "HR took back the approval of your expense to check it again."
                ),
                redirect=reverse("expense-detail", args=[expense.pk]),
                icon="information",
            )
    messages.success(request, _("Approval undone. The expense is back in review."))
    if run is not None:
        messages.info(
            request,
            _("It was taken out of payroll run %(code)s.") % {"code": run.code},
        )
        # Payroll must stop counting the claim: the Sheet shows it Withdrawn.
        if run.sheet_synced_at:
            sync_to_sheet(request, run, quiet=True)
        # The Sheet is updated, but a downloaded file still holds the claim.
        if run.downloaded_at:
            messages.warning(
                request,
                _(
                    "That run was downloaded. Tell payroll not to pay it from that file."
                ),
            )
    return redirect("expense-detail", expense_id=expense_id)


@login_required
def expense_log(request):
    """
    Expense log. Users with the view expense permission see every employee,
    everyone else sees only their own expenses.
    """
    today = timezone.localdate()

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
        .exclude(status=Expense.DRAFT)
        .select_related("employee_id", "category")
        .prefetch_related("proofs")
    )
    # HR see every employee's expenses, in the companies where they hold the
    # view permission; everyone else sees only their own.
    scope = hr_company_scope(request.user, "view_expense")
    can_view_all = scope is None or bool(scope)
    if can_view_all:
        expenses = within_scope(expenses, scope)
    else:
        employee = _get_employee(request)
        expenses = (
            expenses.filter(employee_id=employee) if employee else expenses.none()
        )

    totals = totals_by_currency(expenses)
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
                "currency": item.currency,
                "category": item.category.name if item.category_id else "",
                "claim_id": item.claim_id,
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
            "totals": totals,
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "can_view_all": can_view_all,
        },
    )

"""
expense/payroll.py

Payroll handoff: HR gathers the approved, unpaid expenses of a period into a
payroll run. The run's claims are written to the expense Google Sheet in the
currency they were paid in, and HR marks the run paid once salaries are sent.
The Sheet converts to CAD and the separate payroll Sheet adds each employee's
total by company email; salaries and exchange rates stay outside Horilla.

    Approved ──create run──► in a run (Ready for payroll) ──mark paid──► Paid
                                  │
                                  └──cancel run──► Approved again (free for a later run)

Rules:
- An expense is in at most one active run (database constraint), so it cannot
  be paid twice. Exporting is not paying: only "Mark as paid" makes it Paid.
- One run is open at a time.
- Amounts in different currencies are never added together.
- Payroll finds people by work email (lower case, outer spaces removed); a
  missing or shared one blocks the run. The personal email is never used.
- A run is marked paid only when the Sheet shows every person in it as Ready,
  or HR confirm closing it without the CAD record when the Sheet can't be read.
"""

import csv
import hashlib
import io
import logging
from collections import OrderedDict
from datetime import date, timedelta
from decimal import Decimal

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, DateTimeField, Exists, Min, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST

from employee.models import Employee
from expense import sheets
from expense.access import hr_company_scope, within_scope
from expense.models import Expense, ExpenseReview, PayoutRun, PayoutRunItem
from horilla.decorators import login_required, permission_required
from horilla.export_safety import safe_cell
from notifications.signals import notify

logger = logging.getLogger(__name__)

PAYROLL_PERM = "expense.change_expense"
REFERENCE_MAX = 100
REASON_MAX = 300


def _scope(user):
    """Companies whose expenses this user may send to payroll (None: all)."""
    return hr_company_scope(user, "change_expense")


def _actor_name(user):
    employee = getattr(user, "employee_get", None)
    return (employee.get_full_name() if employee else user.get_username())[:150]


def totals_by_currency(queryset):
    """
    Amount totals per currency, e.g. [("BDT", 1200.50), ("USD", 20)].
    Amounts in different currencies are never added together. Expenses
    recorded before the currency was asked are totalled under "".
    """
    return list(
        queryset.order_by()
        .values_list("currency")
        .annotate(total=Sum("amount"))
        .order_by("currency")
    )


def _sum_by_currency(rows):
    """The same totals for items already loaded (anything with both fields)."""
    totals = {}
    for row in rows:
        totals[row.currency] = totals.get(row.currency, 0) + row.amount
    return sorted(totals.items())


def normalise_email(value):
    """Only case and outer spaces change; dots and plus aliases are kept."""
    return (value or "").strip().lower()


def work_email(employee):
    """
    The work email payroll matches on. Never the personal one: the payroll
    Sheet lists people by work email, so a fallback would not be found there.
    """
    info = getattr(employee, "employee_work_info", None)
    return normalise_email(getattr(info, "email", None))


def reserved_ids():
    """Ids of expenses held by a run that is ready or paid."""
    return PayoutRunItem.objects.filter(active=True).values("expense_id")


def _approved_unpaid(scope):
    """Approved expenses, in ``scope``, that no run has taken yet."""
    return within_scope(
        Expense.objects.filter(status=Expense.APPROVED).exclude(pk__in=reserved_ids()),
        scope,
    )


def waiting_for_payroll(scope):
    """Approved, unpaid expenses in ``scope`` that the next run can take."""
    return _approved_unpaid(scope).exclude(currency="")


def without_currency(scope):
    """
    Approved before the currency was asked. The Sheet could not convert them,
    so they wait until HR sends them back and the employee adds it.
    """
    return _approved_unpaid(scope).filter(currency="")


def eligible_expenses(scope, period_start, period_end, include_older, run=None):
    """
    The expenses a run for this period takes: approved, not in another run,
    dated up to the period end. Older ones (dated before the period) are
    included unless HR leaves them out, so a late approval is never lost.
    For an open ``run``, those HR held for later are left for a later run.
    """
    expenses = waiting_for_payroll(scope).filter(expense_date__lte=period_end)
    if not include_older:
        expenses = expenses.filter(expense_date__gte=period_start)
    if run is not None:
        expenses = expenses.exclude(pk__in=held_for_later(run))
    return expenses.select_related(
        "category", "employee_id", "employee_id__employee_work_info"
    ).order_by("employee_id__employee_first_name", "expense_date", "id")


def held_for_later(run):
    """
    Ids of the expenses HR held for later from this run, and not sent back
    to review since the hold. A claim whose approval was undone and then
    approved again is not held: it is offered to the run again.
    """
    undone_since = ExpenseReview.objects.filter(
        expense=OuterRef("expense"),
        action=ExpenseReview.UNAPPROVED,
        created_at__gte=OuterRef("held_at"),
    )
    return (
        run.items.filter(active=False, held_at__isnull=False)
        .exclude(Exists(undone_since))
        .values("expense_id")
    )


def visible_runs(scope):
    """Runs whose every expense is in ``scope``."""
    runs = PayoutRun.objects.all()
    if scope is None:
        return runs
    outside = Expense.objects.exclude(
        pk__in=within_scope(Expense.objects.all(), scope).values("pk")
    )
    return runs.exclude(items__expense__in=outside).distinct()


def open_run():
    """The run waiting to be paid, if any (only one is allowed at a time)."""
    return PayoutRun.objects.filter(status=PayoutRun.PREPARED).order_by("id").first()


def _get_run(request, run_id):
    run = visible_runs(_scope(request.user)).filter(pk=run_id).first()
    if run is None:
        raise Http404
    return run


def _read_period(params):
    """The period and older-expenses choice from a form, with any errors."""
    errors = []
    try:
        start = date.fromisoformat(params.get("from", ""))
        end = date.fromisoformat(params.get("to", ""))
    except ValueError:
        return None, None, True, [_("Choose a valid From and To date.")]
    if start > end:
        errors.append(_("From must be on or before To."))
    include_older = params.get("older", "1") == "1"
    return start, end, include_older, errors


def _employee_identity(employee):
    return {
        "employee_name": employee.get_full_name()[:300],
        "employee_badge": (employee.badge_id or "")[:50],
        "employee_email": work_email(employee)[:254],
    }


def _new_items(expenses):
    """Unsaved run items for ``expenses``, with who each one pays as of now."""
    return [
        PayoutRunItem(
            expense=expense,
            amount=expense.amount,
            currency=expense.currency,
            employee=expense.employee_id,
            **_employee_identity(expense.employee_id),
        )
        for expense in expenses
    ]


def _summarise(items):
    """One entry per employee: name, badge, email and totals per currency."""
    people = OrderedDict()
    for item in items:
        people.setdefault(item.employee_id, []).append(item)
    return sorted(
        (
            {
                "employee_id": employee_id,
                "employee_name": theirs[0].employee_name,
                "employee_badge": theirs[0].employee_badge,
                "employee_email": theirs[0].employee_email,
                "count": len(theirs),
                "totals": _sum_by_currency(theirs),
            }
            for employee_id, theirs in people.items()
        ),
        key=lambda p: p["employee_name"].lower(),
    )


def _roster():
    """
    Every active employee, whatever company is selected on screen: the payroll
    Sheet is shared, so who may clash on an email must not depend on that.
    """
    return Employee.objects.entire().filter(is_active=True).order_by("pk")


def _email_owners(people):
    """email -> {employee id: name}, over every active employee and the people being paid."""
    owners = {}
    for employee in _roster().select_related("employee_work_info"):
        identity = _employee_identity(employee)
        owners.setdefault(identity["employee_email"], {})[employee.pk] = identity[
            "employee_name"
        ]
    for person in people:
        owners.setdefault(person["employee_email"], {})[person["employee_id"]] = person[
            "employee_name"
        ]
    return owners


def identity_problems(people):
    """
    Employees the salary sheet could not match by email: those with no email
    and those sharing one with any other employee, paid in this run or not.
    Payroll must never guess who is who.
    """
    owners = _email_owners(people)
    missing = [p["employee_name"] for p in people if not p["employee_email"]]
    shared = {
        p["employee_email"]: sorted(owners[p["employee_email"]].values())
        for p in people
        if p["employee_email"] and len(owners[p["employee_email"]]) > 1
    }
    return missing, shared


def _preview_key(expenses):
    """
    A fingerprint of what HR was shown: the expenses, their amounts and the
    emails payroll will match on. A change to any of them refreshes the page.
    """
    lines = sorted(
        f"{e.pk}:{e.amount}:{e.currency}:{work_email(e.employee_id)}" for e in expenses
    )
    return hashlib.sha256("|".join(lines).encode()).hexdigest()


def default_period(scope):
    """
    From the day after the last run's period (or the oldest expense waiting),
    to today: the next run picks up exactly where the last one stopped.
    """
    today = timezone.localdate()
    last = (
        visible_runs(scope)
        .exclude(status=PayoutRun.CANCELLED)
        .order_by("-period_end")
        .values_list("period_end", flat=True)
        .first()
    )
    if last is not None and last < today:
        return last + timedelta(days=1), today
    oldest = waiting_for_payroll(scope).aggregate(oldest=Min("expense_date"))["oldest"]
    start = min(oldest, today) if oldest else today.replace(day=1)
    return start, today


def sheet_status():
    """What the pages show about the Google Sheet connection."""
    return {
        "configured": sheets.is_configured(),
        "url": sheets.sheet_url(),
        "service_email": sheets.service_account_email(),
    }


@login_required
@permission_required(PAYROLL_PERM)
def payroll_home(request):
    """Expenses waiting for payroll, the form to prepare a run, and past runs."""
    scope = _scope(request.user)
    waiting = waiting_for_payroll(scope)
    stats = waiting.aggregate(
        count=Count("id"),
        people=Count("employee_id", distinct=True),
        oldest=Min("expense_date"),
    )
    start, end = default_period(scope)
    runs = list(visible_runs(scope).prefetch_related("items").order_by("-id")[:50])
    for run in runs:
        # A run counts what it pays: not the claims held or taken out of it.
        # A cancelled run shows what it held.
        shown = [
            item
            for item in run.items.all()
            if item.active or run.status == PayoutRun.CANCELLED
        ]
        run.totals = _sum_by_currency(shown)
        run.employee_count = len({item.employee_id for item in shown})
        run.expense_count = len(shown)
    current = open_run()
    return render(
        request,
        "expense/payroll_home.html",
        {
            "waiting": stats,
            "waiting_totals": totals_by_currency(waiting),
            "no_currency": list(
                without_currency(scope).select_related("employee_id").order_by("id")
            ),
            "period_from": start.isoformat(),
            "period_to": end.isoformat(),
            "runs": runs,
            "open_run": current,
            "open_run_visible": bool(current and current in runs),
            "sheet": sheet_status(),
        },
    )


@login_required
@permission_required(PAYROLL_PERM)
def payroll_prepare(request):
    """
    GET: preview what a run for the chosen period would pay.
    POST: create the run from exactly the expenses the preview showed.
    """
    scope = _scope(request.user)
    params = request.POST if request.method == "POST" else request.GET
    start, end, include_older, errors = _read_period(params)
    if errors:
        for error in errors:
            messages.error(request, error)
        return redirect("expense-payroll")

    if request.method == "POST":
        return _create_run(request, scope, start, end, include_older)

    expenses = list(eligible_expenses(scope, start, end, include_older))
    for expense in expenses:
        expense.is_older = expense.expense_date < start
    people = _summarise(_new_items(expenses))
    missing, shared = identity_problems(people)
    waiting = waiting_for_payroll(scope)
    return render(
        request,
        "expense/payroll_prepare.html",
        {
            "period_from": start,
            "period_to": end,
            "include_older": include_older,
            "expenses": expenses,
            "people": people,
            "totals": _sum_by_currency(expenses),
            "older_count": sum(1 for e in expenses if e.is_older),
            "preview_key": _preview_key(expenses),
            "later_count": waiting.filter(expense_date__gt=end).count(),
            "older_left_out": (
                0 if include_older else waiting.filter(expense_date__lt=start).count()
            ),
            "missing_email": missing,
            "shared_email": shared,
            "open_run": open_run(),
            "sheet": sheet_status(),
        },
    )


def _lock_shown_expenses(request, scope, start, end, include_older, run=None):
    """
    The run items for exactly the expenses HR was shown, with their rows
    locked; or None, with a message, if the list changed since (an approval, a
    cancellation, another run, an email) or payroll could not match someone.
    """
    expenses = list(
        eligible_expenses(scope, start, end, include_older, run).select_for_update(
            of=("self",)
        )
    )
    if not expenses or _preview_key(expenses) != request.POST.get("preview_key"):
        messages.warning(
            request,
            _(
                "The expenses waiting for payroll changed since you opened "
                "this page. Check the updated list, then try again."
            ),
        )
        return None
    items = _new_items(expenses)
    missing, shared = identity_problems(_summarise(items))
    if missing or shared:
        messages.error(
            request,
            _(
                "Some employees have no work email, or share one, so payroll "
                "could not match them. Fix their profiles first."
            ),
        )
        return None
    return items


def _save_items(run, items):
    for item in items:
        item.run = run
    PayoutRunItem.objects.bulk_create(items)


def _create_run(request, scope, start, end, include_older):
    back = (
        f"{reverse('expense-payroll-prepare')}?from={start.isoformat()}"
        f"&to={end.isoformat()}&older={'1' if include_older else '0'}"
    )
    still_open = _(
        "Another payroll run is still open. Mark it paid or cancel it before "
        "preparing the next one."
    )
    try:
        with transaction.atomic():
            if open_run():
                messages.error(request, still_open)
                return redirect("expense-payroll")
            items = _lock_shown_expenses(request, scope, start, end, include_older)
            if items is None:
                return redirect(back)
            run = PayoutRun.objects.create(
                period_start=start,
                period_end=end,
                include_older=include_older,
                created_by=request.user,
                created_by_name=_actor_name(request.user),
            )
            _save_items(run, items)
    except IntegrityError:
        # Another run was created, or took one of these expenses, just now.
        if open_run():
            messages.error(request, still_open)
            return redirect("expense-payroll")
        messages.warning(
            request,
            _("Another payroll run took some of these expenses. Check the list again."),
        )
        return redirect(back)
    messages.success(request, _("Payroll run %(code)s is ready.") % {"code": run.code})
    sync_to_sheet(request, run)
    return redirect("expense-payroll-run", run_id=run.pk)


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_add_new(request, run_id):
    """Add expenses approved since the run was created, then sync again."""
    _get_run(request, run_id)
    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().get(pk=run_id)
        if run.status != PayoutRun.PREPARED:
            messages.info(request, _("This run was already closed."))
            return redirect("expense-payroll-run", run_id=run_id)
        items = _lock_shown_expenses(
            request,
            _scope(request.user),
            run.period_start,
            run.period_end,
            run.include_older,
            run,
        )
        if items is None:
            return redirect("expense-payroll-run", run_id=run_id)
        # Payroll finds a person by one email. Someone whose work email
        # changed since the run was prepared would be split across two.
        earlier = dict(
            run.items.filter(active=True).values_list("employee_id", "employee_email")
        )
        changed = sorted(
            {
                item.employee_name
                for item in items
                if earlier.get(item.employee_id, item.employee_email)
                != item.employee_email
            }
        )
        if changed:
            messages.error(
                request,
                _(
                    "The work email of %(names)s changed after this run was "
                    "prepared. Use Hold for later on them (their claims go to the "
                    "next run with the new email), then add the others again."
                )
                % {"names": ", ".join(changed)},
            )
            return redirect("expense-payroll-run", run_id=run_id)
        _save_items(run, items)
    messages.success(
        request,
        _("%(count)s expenses were added to the run.") % {"count": len(items)},
    )
    sync_to_sheet(request, run)
    return redirect("expense-payroll-run", run_id=run_id)


def _run_items(run):
    items = list(
        run.items.filter(active=run.status != PayoutRun.CANCELLED)
        .select_related("run", "expense__category")
        .prefetch_related("expense__reviews")
    )
    for item in items:
        item.approval = _approval(item)
    return items


def _approval(item):
    """The history entry that approved the expense, or None."""
    approvals = [
        r for r in item.expense.reviews.all() if r.action == ExpenseReview.APPROVED
    ]
    return approvals[-1] if approvals else None


def claim_row(item, status):
    """One expense as a row of the Sheet and of the download (sheets.HEADERS)."""
    expense, approval = item.expense, _approval(item)
    return [
        expense.claim_id,
        item.employee_email,
        item.employee_name,
        item.employee_badge,
        expense.expense_date,
        expense.category.name if expense.category_id else "",
        expense.vendor,
        expense.description,
        item.amount,
        item.currency,
        status,
        item.run.code,
        timezone.localtime(approval.created_at).date() if approval else None,
        # Only a claim that was paid: one taken out of the run was not.
        item.run.paid_on if status == sheets.PAID else None,
    ]


def _summary(owners):
    """The summary tab: every active employee, for the open or latest paid run."""
    run = (
        open_run()
        or PayoutRun.objects.filter(status=PayoutRun.PAID).order_by("-id").first()
    )
    return sheets.summary_rows(
        run,
        sorted(email for email in owners if email),
        {email for email, people in owners.items() if len(people) > 1},
        [code for code, _label in Expense.CURRENCY_CHOICES],
    )


def sheet_rows():
    """
    Every claim ever put in a run, once, with its state now: to be paid, paid,
    or taken out of payroll again. The Sheet is always brought to this, so any
    sync repairs whatever an earlier one missed.

    Also returns the summary tab, and the names of people whose email is now
    shared: their unpaid claims are marked so the Sheet does not pay them to
    the wrong person.
    """
    latest = {}
    for item in (
        PayoutRunItem.objects.select_related("run", "expense__category")
        .prefetch_related("expense__reviews")
        .order_by("expense_id", "active", "pk")
    ):
        latest[item.expense_id] = item  # the active one, if any, comes last
    unpaid = [
        i for i in latest.values() if i.active and i.run.status == PayoutRun.PREPARED
    ]
    owners = _email_owners(_summarise(unpaid))
    rows, unclear = [], set()
    for item in latest.values():
        if not item.active:
            status = sheets.WITHDRAWN
        elif item.run.status == PayoutRun.PAID:
            status = sheets.PAID
        elif len(owners[item.employee_email]) > 1:
            status = sheets.CHECK_EMAIL
            unclear.add(item.employee_name)
        else:
            status = sheets.APPROVED
        rows.append(claim_row(item, status))
    return rows, _summary(owners), sorted(unclear)


def sync_to_sheet(request, run, quiet=False):
    """
    Bring the expense Google Sheet up to date and record the outcome on the
    run. A failure never undoes the run: HR sees the reason and can retry, or
    download the file instead.
    """
    if not sheets.is_configured():
        return False
    # Recorded, and committed, before anything is sent: whatever fails later,
    # payroll may hold these amounts, so a cancel must ask and must clear them.
    # The error stays until the write is known to have finished. An open run
    # is always part of what is sent, whichever run the sync started from.
    sent = PayoutRun.objects.filter(Q(pk=run.pk) | Q(status=PayoutRun.PREPARED))
    started = timezone.now()
    sent.update(
        sheet_synced_at=started,
        sheet_error="The last update did not finish. Try again.",
    )
    this = PayoutRun.objects.filter(pk=run.pk)
    with transaction.atomic():
        # One writer at a time, and the claims are read after the lock, so an
        # older state can never be written over a newer one.
        PayoutRun.objects.select_for_update().order_by("pk").first()
        rows, summary, unclear = sheet_rows()
        try:
            sheets.write_claims(rows, summary)
        except sheets.SheetSyncError as error:
            this.update(sheet_error=str(error)[:500])
            messages.error(
                request,
                _("Could not update the expense Google Sheet: %(reason)s")
                % {"reason": error},
            )
            return False
        except Exception:
            logger.exception("Expense sheet sync failed for run %s", run.pk)
            messages.error(
                request, _("Could not update the expense Google Sheet. Try again.")
            )
            return False
        # Every claim was written, so earlier failures are repaired too. A
        # marker set after this sync started belongs to a change this write
        # may not hold: it stays until that change's own sync finishes.
        PayoutRun.objects.exclude(sheet_error="").filter(
            sheet_synced_at__lte=started
        ).update(sheet_error="")
    if unclear:
        messages.warning(
            request,
            _(
                "These employees now share an email, so their claims are marked "
                "Check email and not counted. Fix their profiles and update the "
                "sheet: %(names)s"
            )
            % {"names": ", ".join(unclear)},
        )
    if not quiet:
        messages.success(request, _("The expense Google Sheet is updated."))
    return True


@login_required
@permission_required(PAYROLL_PERM)
def payroll_run(request, run_id):
    """One run: who it pays, its expenses, sync, download, mark paid or cancel."""
    run = _get_run(request, run_id)
    items = _run_items(run)
    people = _summarise(items)
    for person in people:
        person["cad"] = run.cad_paid.get(person["employee_email"])
    checks = paid_checks(run, items) if run.status == PayoutRun.PREPARED else None
    new = []
    if run.status == PayoutRun.PREPARED:
        new = list(
            eligible_expenses(
                _scope(request.user),
                run.period_start,
                run.period_end,
                run.include_older,
                run,
            )
        )
    return render(
        request,
        "expense/payroll_run.html",
        {
            "run": run,
            "items": items,
            "people": people,
            # Only when everyone's is known: a partial sum would mislead.
            "cad_total": (
                sum(Decimal(person["cad"]) for person in people)
                if people and all(person["cad"] for person in people)
                else None
            ),
            "totals": _sum_by_currency(items),
            "expense_count": len(items),
            "employee_count": len(people),
            "new_expenses": new,
            "new_totals": _sum_by_currency(new),
            "preview_key": _preview_key(new),
            "today": timezone.localdate().isoformat(),
            "sheet": sheet_status(),
            "can_sync": _can_sync(run),
            "checks": checks,
            "held": _held_people(run),
        },
    )


def _held_people(run):
    """Names of people HR took out of this open run, for a later one."""
    if run.status != PayoutRun.PREPARED:
        return []
    paid_here = run.items.filter(active=True).values("employee_id")
    return sorted(
        set(
            run.items.filter(
                expense_id__in=held_for_later(run), expense__status=Expense.APPROVED
            )
            .exclude(employee_id__in=paid_here)
            .values_list("employee_name", flat=True)
        )
    )


def _can_sync(run):
    """A cancelled run that was never sent has nothing to update."""
    return run.status != PayoutRun.CANCELLED or bool(run.sheet_synced_at)


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_sync(request, run_id):
    """Bring the Google Sheet up to date again (safe to repeat)."""
    run = _get_run(request, run_id)
    if not sheets.is_configured():
        messages.error(request, _("The expense Google Sheet is not connected yet."))
    elif _can_sync(run):
        sync_to_sheet(request, run)
    return redirect("expense-payroll-run", run_id=run.pk)


@login_required
@permission_required(PAYROLL_PERM)
def payroll_export(request, run_id, fmt):
    """
    The run as a file, with the same columns as the Sheet. Every text cell is
    guarded so a vendor name cannot run as a spreadsheet formula.
    """
    if fmt not in ("xlsx", "csv"):
        raise Http404
    run = _get_run(request, run_id)
    if run.status == PayoutRun.CANCELLED:
        messages.error(request, _("A cancelled run cannot be downloaded."))
        return redirect("expense-payroll-run", run_id=run.pk)
    status = sheets.PAID if run.status == PayoutRun.PAID else sheets.APPROVED
    rows = [claim_row(item, status) for item in _run_items(run)]
    filename = f"{run.code}-expenses"

    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(sheets.HEADERS)
        for row in rows:
            writer.writerow([safe_cell(_plain(value)) for value in row])
        response = HttpResponse(
            "﻿" + buffer.getvalue(), content_type="text/csv; charset=utf-8"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
    else:
        response = HttpResponse(
            _workbook(rows),
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'

    # One statement, so it cannot pass a cancel: either the download is on
    # record first (cancel then asks to confirm) or the file is not handed out.
    still_live = (
        PayoutRun.objects.filter(pk=run.pk)
        .exclude(status=PayoutRun.CANCELLED)
        .update(
            downloaded_at=Coalesce(
                "downloaded_at",
                Value(timezone.now(), output_field=DateTimeField()),
            )
        )
    )
    if not still_live:
        messages.error(request, _("A cancelled run cannot be downloaded."))
        return redirect("expense-payroll-run", run_id=run.pk)
    return response


def _plain(value):
    return value.isoformat() if isinstance(value, date) else value


def _workbook(rows):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    book = Workbook()
    sheet = book.active
    sheet.title = "Expenses"
    sheet.append(sheets.HEADERS)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="F2F2F2")
    for row in rows:
        # Only text can hold a formula; amounts and dates stay numbers and dates.
        sheet.append([safe_cell(v) if isinstance(v, str) else v for v in row])
    for column, header in zip(sheet.columns, sheets.HEADERS):
        width = max([len(header)] + [len(str(c.value or "")) for c in column])
        sheet.column_dimensions[column[0].column_letter].width = min(width + 2, 50)
        for cell in column[1:]:
            if isinstance(cell.value, date):
                cell.number_format = "yyyy-mm-dd"
    sheet.freeze_panes = "A2"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def paid_checks(run, items=None):
    """
    What stands between this run and Mark as paid.

    - ``problems``: reasons it must not be marked paid now (a shared or
      missing email, CHECK RATE or CHECK EMAIL on the Sheet, someone missing
      from the Sheet). Each one names the people.
    - ``unreadable``: why the CAD amounts can't be read from the Sheet. HR may
      still close the run, after confirming they keep the record themselves.
    - ``cad``: {email: CAD total} as the Sheet shows it now.
    """
    if items is None:
        items = list(run.items.filter(active=True))
    people = _summarise(items)
    problems, cad, unreadable = [], {}, ""
    if not people:
        problems.append(_("This run holds no expenses. Cancel it instead."))
        return {"problems": problems, "unreadable": unreadable, "cad": cad}
    missing, shared = identity_problems(people)
    if missing:
        problems.append(
            _("No work email: %(names)s. Add it to their profile.")
            % {"names": ", ".join(missing)}
        )
    for email, names in shared.items():
        problems.append(
            _("%(names)s share the work email %(email)s. Fix their profiles.")
            % {"names": ", ".join(names), "email": email}
        )

    if not sheets.is_configured():
        unreadable = _("The expense Google Sheet is not connected.")
    elif not run.sheet_synced_at:
        unreadable = _("This run was never sent to the Sheet.")
    elif run.sheet_error:
        unreadable = _("The last Sheet update did not finish. Update the sheet again.")
    else:
        try:
            summary = sheets.read_summary()
        except Exception:
            logger.exception("Could not read the Sheet summary for run %s", run.pk)
            summary = None
            unreadable = _("Google did not answer when the CAD totals were read.")
        if summary is not None:
            by_check = {}
            for person in people:
                email = person["employee_email"]
                total, check = summary.get(email, (None, ""))
                if total is not None:
                    cad[email] = total
                elif email:
                    by_check.setdefault(check, []).append(person["employee_name"])
            for check, names in sorted(by_check.items()):
                names = ", ".join(names)
                if check == sheets.CHECK_RATE:
                    message = _(
                        "CHECK RATE for %(names)s: Google has no exchange rate for "
                        "one of their currencies right now. Wait, then reload."
                    )
                elif check == sheets.CHECK_EMAIL.upper():
                    message = _(
                        "CHECK EMAIL for %(names)s: their work email is shared. "
                        "Fix their profiles, then update the sheet."
                    )
                elif not check:
                    message = _(
                        "%(names)s not on the Sheet summary yet. Update the sheet again."
                    )
                else:
                    message = _("%(names)s: the Sheet shows %(check)s.")
                problems.append(message % {"names": names, "check": check})
    return {"problems": problems, "unreadable": unreadable, "cad": cad}


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_hold(request, run_id):
    """
    Take one person's expenses out of an open run: they are paid on another
    date, with a later run. Their claims go back to waiting for payroll and
    show Withdrawn on the Sheet until a run takes them again.
    """
    _get_run(request, run_id)
    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().get(pk=run_id)
        if run.status != PayoutRun.PREPARED:
            messages.info(request, _("This run was already closed."))
            return redirect("expense-payroll-run", run_id=run_id)
        # A downloaded file can't be changed: payroll could still pay these
        # from it, and a later run would pay them again.
        if run.downloaded_at and request.POST.get("confirm") != "1":
            messages.error(
                request,
                _(
                    "This run was downloaded. Confirm payroll will not pay these "
                    "claims from that file before you hold them."
                ),
            )
            return redirect("expense-payroll-run", run_id=run_id)
        theirs = run.items.filter(active=True, employee_id=request.POST.get("employee"))
        name = theirs.values_list("employee_name", flat=True).first()
        count = theirs.update(active=False, held_at=timezone.now())
    if not count:
        messages.info(request, _("Nothing of theirs is left in this run."))
        return redirect("expense-payroll-run", run_id=run_id)
    messages.success(
        request,
        _(
            "%(name)s's %(count)s expenses are out of this run and wait for a "
            "later one."
        )
        % {"name": name, "count": count},
    )
    if run.sheet_synced_at:
        sync_to_sheet(request, run, quiet=True)
    if run.downloaded_at:
        messages.warning(
            request,
            _("This run was downloaded. Tell payroll not to pay these from that file."),
        )
    return redirect("expense-payroll-run", run_id=run_id)


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_mark_paid(request, run_id):
    """
    The money was sent: the run and its expenses become Paid, each expense's
    history records it, and each employee is told.
    """
    _get_run(request, run_id)
    reference = (request.POST.get("reference") or "").strip()
    try:
        paid_on = date.fromisoformat(request.POST.get("paid_on", ""))
    except ValueError:
        paid_on = None
    if paid_on is None or paid_on > timezone.localdate():
        messages.error(
            request, _("Enter the date the money was sent (not in the future).")
        )
        return redirect("expense-payroll-run", run_id=run_id)
    if len(reference) > REFERENCE_MAX:
        messages.error(
            request, _("Keep the payment reference to 100 characters or fewer.")
        )
        return redirect("expense-payroll-run", run_id=run_id)

    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().get(pk=run_id)
        if run.status != PayoutRun.PREPARED:
            messages.info(request, _("This run was already closed."))
            return redirect("expense-payroll-run", run_id=run_id)
        if paid_on < timezone.localtime(run.created_at).date():
            messages.error(
                request, _("The payment date cannot be before the run was prepared.")
            )
            return redirect("expense-payroll-run", run_id=run_id)
        items = list(run.items.filter(active=True))
        checks = paid_checks(run, items)
        if checks["problems"]:
            for problem in checks["problems"]:
                messages.error(request, problem)
            return redirect("expense-payroll-run", run_id=run_id)
        # An approved claim this run could pay must not be left out unseen:
        # HR add it, or confirm it waits for the next run.
        left_out = list(
            eligible_expenses(
                _scope(request.user),
                run.period_start,
                run.period_end,
                run.include_older,
                run,
            ).select_related(None)
        )
        if left_out and request.POST.get("left_out") != "1":
            messages.error(
                request,
                _(
                    "%(count)s approved claims for this period are not in this run: "
                    "%(claims)s. Add them to the run, or confirm they wait for the "
                    "next one."
                )
                % {
                    "count": len(left_out),
                    "claims": ", ".join(e.claim_id for e in left_out),
                },
            )
            return redirect("expense-payroll-run", run_id=run_id)
        if checks["unreadable"] and request.POST.get("without_cad") != "1":
            messages.error(
                request,
                _(
                    "The CAD amounts could not be read from the Sheet: %(reason)s "
                    "Confirm you keep the payroll record yourself, or fix the Sheet "
                    "first."
                )
                % {"reason": checks["unreadable"]},
            )
            return redirect("expense-payroll-run", run_id=run_id)
        expenses = list(
            Expense.objects.select_for_update(of=("self",))
            .select_related("employee_id__employee_user_id")
            .filter(pk__in=[item.expense_id for item in items])
        )
        run.status = PayoutRun.PAID
        run.paid_on = paid_on
        run.payment_reference = reference
        run.cad_paid = checks["cad"]
        run.closed_by_name = _actor_name(request.user)
        run.closed_at = timezone.now()
        run.save()
        note = _("Paid in payroll run %(code)s on %(date)s.") % {
            "code": run.code,
            "date": paid_on.strftime("%d %b %Y"),
        }
        for expense in expenses:
            expense.status = Expense.PAID
            expense.save(update_fields=["status"])
            ExpenseReview.objects.create(
                expense=expense,
                action=ExpenseReview.PAID,
                actor=request.user,
                actor_name=_actor_name(request.user),
                note=str(note),
                snapshot=expense.snapshot(),
            )
        for user in {e.employee_id.employee_user_id for e in expenses} - {None}:
            notify.send(
                request.user.employee_get,
                recipient=user,
                verb=gettext_noop("Your approved expenses were paid with payroll."),
                redirect=reverse("expense-mine"),
                icon="checkmark",
            )
    messages.success(
        request,
        _("Run %(code)s is marked paid. %(count)s expenses are now Paid.")
        % {"code": run.code, "count": len(expenses)},
    )
    # The claims stay on the Sheet as Paid, so they leave the next payout.
    sync_to_sheet(request, run, quiet=True)
    return redirect("expense-payroll-run", run_id=run_id)


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_cancel(request, run_id):
    """
    Cancel a run not yet paid. Its expenses go back to waiting for payroll.
    Once payroll may hold the amounts (downloaded or synced), HR must confirm
    payroll will not pay it.
    """
    _get_run(request, run_id)
    reason = (request.POST.get("reason") or "").strip()
    if not reason or len(reason) > REASON_MAX:
        messages.error(
            request, _("Write why the run is cancelled (up to 300 characters).")
        )
        return redirect("expense-payroll-run", run_id=run_id)

    with transaction.atomic():
        run = PayoutRun.objects.select_for_update().get(pk=run_id)
        if run.status != PayoutRun.PREPARED:
            messages.info(request, _("This run was already closed."))
            return redirect("expense-payroll-run", run_id=run_id)
        if run.handed_off and request.POST.get("confirm") != "1":
            messages.error(
                request,
                _(
                    "Payroll may already have this run (it was downloaded or sent "
                    "to the sheet). Confirm payroll will not pay it before you cancel."
                ),
            )
            return redirect("expense-payroll-run", run_id=run_id)
        run.items.filter(active=True).update(active=False)
        run.status = PayoutRun.CANCELLED
        run.cancel_reason = reason
        run.closed_by_name = _actor_name(request.user)
        run.closed_at = timezone.now()
        run.save()
    messages.success(
        request,
        _("Run %(code)s is cancelled. Its expenses are waiting for payroll again.")
        % {"code": run.code},
    )
    # Payroll must stop counting these claims: the Sheet shows them Withdrawn.
    if run.sheet_synced_at and sheets.is_configured():
        if not sync_to_sheet(request, run, quiet=True):
            # Stay on the run, where the error and the retry button are.
            return redirect("expense-payroll-run", run_id=run_id)
    return redirect("expense-payroll")


def active_payout(expense):
    """The run that holds this expense now (ready or paid), or None."""
    item = (
        expense.payout_items.filter(active=True).select_related("run").first()
        if expense.pk
        else None
    )
    return item.run if item else None

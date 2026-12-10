"""
expense/payroll.py

Payroll handoff: HR gathers approved expenses into a payroll run, downloads
the run as a sheet for the salary workbook, and marks it paid once the money
is sent. The salary workbook stays outside Horilla; only expense amounts leave.

    Approved ──prepare run──► in a run (Ready for payroll) ──mark paid──► Paid
                                   │
                                   └──cancel run──► Approved again (free for a later run)
"""

import csv
import io
from collections import OrderedDict
from datetime import date, timedelta

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, Min, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST

from expense.access import hr_company_scope, within_scope
from expense.models import Expense, ExpenseReview, PayoutRun, PayoutRunItem
from horilla.decorators import login_required, permission_required
from horilla.export_safety import safe_cell
from notifications.signals import notify

PAYROLL_PERM = "expense.change_expense"
REFERENCE_MAX = 100
REASON_MAX = 300

SUMMARY_HEADERS = [
    "Run ID",
    "Employee ID",
    "Employee",
    "Company Email",
    "Period From",
    "Period To",
    "Expenses",
    "Reimbursement",
    "Status",
]
CLAIM_HEADERS = [
    "Run ID",
    "Expense ID",
    "Employee ID",
    "Employee",
    "Company Email",
    "Expense Date",
    "Vendor",
    "Description",
    "Amount",
    "Approved On",
    "Approved By",
]


def _scope(user):
    """Companies whose expenses this user may send to payroll (None: all)."""
    return hr_company_scope(user, "change_expense")


def _actor_name(user):
    employee = getattr(user, "employee_get", None)
    return (employee.get_full_name() if employee else user.get_username())[:150]


def reserved_ids():
    """Ids of expenses held by a run that is ready or paid."""
    return PayoutRunItem.objects.filter(active=True).values("expense_id")


def waiting_for_payroll(scope):
    """Approved expenses, in ``scope``, that no run has taken yet."""
    return within_scope(
        Expense.objects.filter(status=Expense.APPROVED).exclude(pk__in=reserved_ids()),
        scope,
    )


def eligible_expenses(scope, period_start, period_end, include_older):
    """
    The expenses a run for this period takes: approved, not in another run,
    dated up to the period end. Older ones (dated before the period) are
    included unless HR leaves them out, so a late approval is never lost.
    """
    expenses = waiting_for_payroll(scope).filter(expense_date__lte=period_end)
    if not include_older:
        expenses = expenses.filter(expense_date__gte=period_start)
    return expenses.select_related(
        "employee_id", "employee_id__employee_work_info"
    ).order_by("employee_id__employee_first_name", "expense_date", "id")


def visible_runs(scope):
    """Runs whose every expense is in ``scope``."""
    runs = PayoutRun.objects.all()
    if scope is None:
        return runs
    outside = Expense.objects.exclude(
        pk__in=within_scope(Expense.objects.all(), scope).values("pk")
    )
    return runs.exclude(items__expense__in=outside).distinct()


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
        "employee_email": (employee.get_mail() or "").strip().lower()[:254],
    }


def _summarise(rows):
    """
    One entry per employee: name, badge, email, count and total. ``rows`` are
    dicts with the employee fields, ``employee_id`` and ``amount``.
    """
    people = OrderedDict()
    for row in rows:
        person = people.setdefault(
            row["employee_id"],
            {
                "employee_name": row["employee_name"],
                "employee_badge": row["employee_badge"],
                "employee_email": row["employee_email"],
                "count": 0,
                "total": 0,
            },
        )
        person["count"] += 1
        person["total"] += row["amount"]
    return sorted(people.values(), key=lambda p: p["employee_name"].lower())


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


@login_required
@permission_required(PAYROLL_PERM)
def payroll_home(request):
    """Expenses waiting for payroll, the form to prepare a run, and past runs."""
    scope = _scope(request.user)
    waiting = waiting_for_payroll(scope)
    stats = waiting.aggregate(
        count=Count("id"), total=Sum("amount"), oldest=Min("expense_date")
    )
    start, end = default_period(scope)
    runs = list(visible_runs(scope).order_by("-id")[:50])
    return render(
        request,
        "expense/payroll_home.html",
        {
            "waiting_count": stats["count"] or 0,
            "waiting_total": stats["total"] or 0,
            "waiting_oldest": stats["oldest"],
            "waiting_people": waiting.values("employee_id").distinct().count(),
            "period_from": start.isoformat(),
            "period_to": end.isoformat(),
            "runs": runs,
            "open_runs": [run for run in runs if run.status == PayoutRun.PREPARED],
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
    rows = []
    for expense in expenses:
        identity = _employee_identity(expense.employee_id)
        expense.is_older = expense.expense_date < start
        rows.append(
            {
                **identity,
                "employee_id": expense.employee_id_id,
                "amount": expense.amount,
            }
        )
    people = _summarise(rows)
    missing_email = [p for p in people if not p["employee_email"]]
    later = waiting_for_payroll(scope).filter(expense_date__gt=end).count()
    older_left_out = (
        0
        if include_older
        else waiting_for_payroll(scope).filter(expense_date__lt=start).count()
    )
    return render(
        request,
        "expense/payroll_prepare.html",
        {
            "period_from": start,
            "period_to": end,
            "include_older": include_older,
            "expenses": expenses,
            "people": people,
            "total": sum(e.amount for e in expenses),
            "older_count": sum(1 for e in expenses if e.is_older),
            "expense_ids": ",".join(
                str(e.pk) for e in sorted(expenses, key=lambda e: e.pk)
            ),
            "later_count": later,
            "older_left_out": older_left_out,
            "missing_email": missing_email,
        },
    )


def _create_run(request, scope, start, end, include_older):
    back = (
        f"{reverse('expense-payroll-prepare')}?from={start.isoformat()}"
        f"&to={end.isoformat()}&older={'1' if include_older else '0'}"
    )
    try:
        shown = {int(i) for i in request.POST.get("expense_ids", "").split(",") if i}
    except ValueError:
        shown = set()
    try:
        with transaction.atomic():
            expenses = list(
                eligible_expenses(scope, start, end, include_older).select_for_update(
                    of=("self",)
                )
            )
            # Approvals, cancellations or another run since the preview change
            # what this run would pay: show the new list before taking it.
            if not expenses or {e.pk for e in expenses} != shown:
                messages.warning(
                    request,
                    _(
                        "The expenses waiting for payroll changed since you opened "
                        "this page. Check the updated list, then create the run."
                    ),
                )
                return redirect(back)
            items = []
            for expense in expenses:
                items.append(
                    PayoutRunItem(
                        expense=expense,
                        amount=expense.amount,
                        employee=expense.employee_id,
                        **_employee_identity(expense.employee_id),
                    )
                )
            run = PayoutRun.objects.create(
                period_start=start,
                period_end=end,
                expense_count=len(items),
                employee_count=len({item.employee_id for item in items}),
                total_amount=sum(item.amount for item in items),
                created_by=request.user,
                created_by_name=_actor_name(request.user),
            )
            for item in items:
                item.run = run
            PayoutRunItem.objects.bulk_create(items)
    except IntegrityError:
        # Another run took one of these expenses at the same moment.
        messages.warning(
            request,
            _("Another payroll run took some of these expenses. Check the list again."),
        )
        return redirect(back)
    messages.success(
        request,
        _("Payroll run %(code)s is ready. Download it for the salary sheet.")
        % {"code": run.code},
    )
    return redirect("expense-payroll-run", run_id=run.pk)


def _run_rows(run):
    """The run's expenses with who they pay, and the per-employee summary."""
    items = list(
        run.items.filter(active=run.status != PayoutRun.CANCELLED)
        .select_related("expense")
        .prefetch_related("expense__reviews")
    )
    for item in items:
        approval = [
            r for r in item.expense.reviews.all() if r.action == ExpenseReview.APPROVED
        ]
        item.approval = approval[-1] if approval else None
    people = _summarise(
        [
            {
                "employee_id": item.employee_id,
                "employee_name": item.employee_name,
                "employee_badge": item.employee_badge,
                "employee_email": item.employee_email,
                "amount": item.amount,
            }
            for item in items
        ]
    )
    return items, people


@login_required
@permission_required(PAYROLL_PERM)
def payroll_run(request, run_id):
    """One run: who it pays, its expenses, download, mark paid or cancel."""
    run = _get_run(request, run_id)
    items, people = _run_rows(run)
    return render(
        request,
        "expense/payroll_run.html",
        {
            "run": run,
            "items": items,
            "people": people,
            "missing_email": [p for p in people if not p["employee_email"]],
            "today": timezone.localdate().isoformat(),
        },
    )


def _sheet_rows(run, items, people):
    status = "PAID" if run.status == PayoutRun.PAID else "READY"
    summary = [
        [
            run.code,
            person["employee_badge"],
            person["employee_name"],
            person["employee_email"],
            run.period_start,
            run.period_end,
            person["count"],
            person["total"],
            status,
        ]
        for person in people
    ]
    claims = [
        [
            run.code,
            item.expense_id,
            item.employee_badge,
            item.employee_name,
            item.employee_email,
            item.expense.expense_date,
            item.expense.vendor,
            item.expense.description,
            item.amount,
            (
                timezone.localtime(item.approval.created_at).date()
                if item.approval
                else None
            ),
            item.approval.actor_name if item.approval else "",
        ]
        for item in items
    ]
    return summary, claims


@login_required
@permission_required(PAYROLL_PERM)
def payroll_export(request, run_id, fmt):
    """
    The run as a sheet for the salary workbook: one row per employee (and, in
    the Excel file, a second tab listing every expense). Every text cell is
    guarded so a vendor name cannot run as a spreadsheet formula.
    """
    if fmt not in ("xlsx", "csv"):
        raise Http404
    run = _get_run(request, run_id)
    if run.status == PayoutRun.CANCELLED:
        messages.error(request, _("A cancelled run cannot be downloaded."))
        return redirect("expense-payroll-run", run_id=run.pk)
    items, people = _run_rows(run)
    summary, claims = _sheet_rows(run, items, people)
    filename = f"{run.code}-payroll"

    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(SUMMARY_HEADERS)
        for row in summary:
            writer.writerow([safe_cell(_plain(value)) for value in row])
        response = HttpResponse(
            "﻿" + buffer.getvalue(), content_type="text/csv; charset=utf-8"
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
    else:
        response = HttpResponse(
            _workbook(summary, claims),
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ),
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'

    if run.downloaded_at is None:
        PayoutRun.objects.filter(pk=run.pk, downloaded_at__isnull=True).update(
            downloaded_at=timezone.now()
        )
    return response


def _plain(value):
    return value.isoformat() if isinstance(value, date) else value


def _workbook(summary, claims):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    book = Workbook()
    tabs = [
        ("Payroll_Summary", SUMMARY_HEADERS, summary),
        ("Expenses", CLAIM_HEADERS, claims),
    ]
    for index, (title, headers, rows) in enumerate(tabs):
        sheet = book.active if index == 0 else book.create_sheet()
        sheet.title = title
        sheet.append(headers)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="F2F2F2")
        for row in rows:
            sheet.append([safe_cell(value) for value in row])
        for column, header in zip(sheet.columns, headers):
            width = max([len(header)] + [len(str(c.value or "")) for c in column])
            sheet.column_dimensions[column[0].column_letter].width = min(width + 2, 50)
            for cell in column[1:]:
                if isinstance(cell.value, date):
                    cell.number_format = "yyyy-mm-dd"
        sheet.freeze_panes = "A2"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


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
        items = list(run.items.filter(active=True))
        expenses = list(
            Expense.objects.select_for_update(of=("self",))
            .select_related("employee_id__employee_user_id")
            .filter(pk__in=[item.expense_id for item in items])
        )
        run.status = PayoutRun.PAID
        run.paid_on = paid_on
        run.payment_reference = reference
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
                redirect=reverse("expense-log"),
                icon="checkmark",
            )
    messages.success(
        request,
        _("Run %(code)s is marked paid. %(count)s expenses are now Paid.")
        % {"code": run.code, "count": len(expenses)},
    )
    return redirect("expense-payroll-run", run_id=run_id)


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_cancel(request, run_id):
    """
    Cancel a run not yet paid. Its expenses go back to waiting for payroll.
    After the sheet was downloaded, HR must confirm payroll will not pay it.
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
        if run.downloaded_at and request.POST.get("confirm") != "1":
            messages.error(
                request,
                _(
                    "This run was already downloaded. Confirm that payroll will "
                    "not pay it before you cancel."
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
    return redirect("expense-payroll")


def active_payout(expense):
    """The run that holds this expense now (ready or paid), or None."""
    item = (
        expense.payout_items.filter(active=True).select_related("run").first()
        if expense.pk
        else None
    )
    return item.run if item else None

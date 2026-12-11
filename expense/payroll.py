"""
expense/payroll.py

Payroll handoff: HR gathers approved expenses into a payroll run. The run is
written to the payroll Google Sheet automatically (and can be downloaded),
and HR marks it paid once salaries are sent. The salary workbook stays outside
Horilla; only expense totals per company email leave.

    Approved ──prepare run──► in a run (Ready for payroll) ──mark paid──► Paid
                                   │
                                   └──cancel run──► Approved again (free for a later run)

Rules (from the People Ops payroll runbook):
- An expense is in at most one active run (database constraint).
- One run is open at a time, so the sheet always shows exactly one run.
- Every employee in a run has one normalised company email (lower case,
  outer spaces removed); a missing or shared email blocks the run.
- The CAD rate is entered per run and fixed; paid runs never recalculate.
"""

import csv
import io
import logging
from collections import OrderedDict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Count, Min, Q, Sum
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
MAX_RATE = Decimal("1000000")
CENT = Decimal("0.01")

SUMMARY_HEADERS = [
    "Run ID",
    "Employee ID",
    "Employee",
    "Company Email",
    "Period From",
    "Period To",
    "Expenses",
    "Reimbursement (local)",
    "Reimbursement CAD",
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
    "Amount (local)",
    "Approved On",
    "Approved By",
]


def _scope(user):
    """Companies whose expenses this user may send to payroll (None: all)."""
    return hr_company_scope(user, "change_expense")


def _actor_name(user):
    employee = getattr(user, "employee_get", None)
    return (employee.get_full_name() if employee else user.get_username())[:150]


def to_cad(amount, rate):
    """Local-currency amount in CAD at ``rate`` (local per 1 CAD), to the cent."""
    return (Decimal(amount) / Decimal(rate)).quantize(CENT, rounding=ROUND_HALF_UP)


def normalise_email(value):
    """Only case and outer spaces change; dots and plus aliases are kept."""
    return (value or "").strip().lower()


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


def _read_rate(value):
    """A positive CAD rate with up to 4 decimals, or None."""
    try:
        rate = Decimal((value or "").strip().replace(",", ""))
    except InvalidOperation:
        return None
    if not rate.is_finite() or rate <= 0 or rate > MAX_RATE:
        return None
    if rate != rate.quantize(Decimal("0.0001")):
        return None
    return rate


def last_rate():
    run = PayoutRun.objects.exclude(status=PayoutRun.CANCELLED).order_by("-id").first()
    return run.cad_rate if run else None


def _employee_identity(employee):
    return {
        "employee_name": employee.get_full_name()[:300],
        "employee_badge": (employee.badge_id or "")[:50],
        "employee_email": normalise_email(employee.get_mail())[:254],
    }


def _summarise(rows, rate=None):
    """
    One entry per employee: name, badge, email, count, total and (with a
    rate) the CAD total. ``rows`` are dicts with the employee fields,
    ``employee_id`` and ``amount``.
    """
    people = OrderedDict()
    for row in rows:
        person = people.setdefault(
            row["employee_id"],
            {
                "employee_id": row["employee_id"],
                "employee_name": row["employee_name"],
                "employee_badge": row["employee_badge"],
                "employee_email": row["employee_email"],
                "count": 0,
                "total": 0,
            },
        )
        person["count"] += 1
        person["total"] += row["amount"]
    for person in people.values():
        person["total_cad"] = to_cad(person["total"], rate) if rate else None
    return sorted(people.values(), key=lambda p: p["employee_name"].lower())


def identity_problems(people):
    """
    Employees the salary sheet could not match by email: those with no email
    and those sharing one. Payroll must never guess who is who.
    """
    missing = [p["employee_name"] for p in people if not p["employee_email"]]
    seen = {}
    for person in people:
        if person["employee_email"]:
            seen.setdefault(person["employee_email"], []).append(
                person["employee_name"]
            )
    shared = {email: names for email, names in seen.items() if len(names) > 1}
    return missing, shared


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
        count=Count("id"), total=Sum("amount"), oldest=Min("expense_date")
    )
    start, end = default_period(scope)
    runs = list(visible_runs(scope).order_by("-id")[:50])
    current = open_run()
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
    missing, shared = identity_problems(people)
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
            "missing_email": missing,
            "shared_email": shared,
            "open_run": open_run(),
            "rate": last_rate() or "",
            "sheet": sheet_status(),
        },
    )


def _create_run(request, scope, start, end, include_older):
    back = (
        f"{reverse('expense-payroll-prepare')}?from={start.isoformat()}"
        f"&to={end.isoformat()}&older={'1' if include_older else '0'}"
    )
    rate = _read_rate(request.POST.get("rate"))
    if rate is None:
        messages.error(
            request,
            _("Enter the CAD rate: how much local currency is 1 CAD (e.g. 88.5)."),
        )
        return redirect(back)
    try:
        shown = {int(i) for i in request.POST.get("expense_ids", "").split(",") if i}
    except ValueError:
        shown = set()
    try:
        with transaction.atomic():
            # Taking the row lock on open runs serialises run creation: two HR
            # users cannot open two runs at the same moment.
            if (
                PayoutRun.objects.select_for_update()
                .filter(status=PayoutRun.PREPARED)
                .exists()
            ):
                messages.error(
                    request,
                    _(
                        "Another payroll run is still open. Mark it paid or cancel "
                        "it before preparing the next one."
                    ),
                )
                return redirect("expense-payroll")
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
            items = [
                PayoutRunItem(
                    expense=expense,
                    amount=expense.amount,
                    employee=expense.employee_id,
                    **_employee_identity(expense.employee_id),
                )
                for expense in expenses
            ]
            people = _summarise(
                [
                    {
                        "employee_id": i.employee_id,
                        "employee_name": i.employee_name,
                        "employee_badge": i.employee_badge,
                        "employee_email": i.employee_email,
                        "amount": i.amount,
                    }
                    for i in items
                ],
                rate,
            )
            missing, shared = identity_problems(people)
            if missing or shared:
                messages.error(
                    request,
                    _(
                        "Some employees have no email, or share one, so payroll "
                        "could not match them. Fix their profiles first."
                    ),
                )
                return redirect(back)
            run = PayoutRun.objects.create(
                period_start=start,
                period_end=end,
                expense_count=len(items),
                employee_count=len(people),
                total_amount=sum(item.amount for item in items),
                cad_rate=rate,
                total_cad=sum((p["total_cad"] for p in people), Decimal("0")),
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
    messages.success(request, _("Payroll run %(code)s is ready.") % {"code": run.code})
    sync_to_sheet(request, run)
    return redirect("expense-payroll-run", run_id=run.pk)


def _run_items(run):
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
    return items


def _run_people(run, items):
    return _summarise(
        [
            {
                "employee_id": item.employee_id,
                "employee_name": item.employee_name,
                "employee_badge": item.employee_badge,
                "employee_email": item.employee_email,
                "amount": item.amount,
            }
            for item in items
        ],
        run.cad_rate,
    )


def sheet_rows(run, people, scope):
    """
    The sheet rows: everyone the run pays, plus every other active employee
    in ``scope`` with an email at zero. Payroll then finds every employee, and
    a missing row really means a problem (shown as CHECK DATA), not "no
    expenses". An email held by two people is left out so it cannot match.
    """
    rows = [
        {
            "employee_email": p["employee_email"],
            "employee_name": p["employee_name"],
            "employee_badge": p["employee_badge"],
            "total": p["total"],
            "total_cad": p["total_cad"],
            "count": p["count"],
        }
        for p in people
    ]
    paid_ids = {p["employee_id"] for p in people}
    others = Employee.objects.filter(is_active=True).exclude(pk__in=paid_ids)
    if scope is not None:
        others = others.filter(
            Q(employee_work_info__company_id__in=scope)
            | Q(employee_work_info__company_id__isnull=True)
        )
    taken = {r["employee_email"] for r in rows}
    zero = {}
    for employee in others.select_related("employee_work_info"):
        identity = _employee_identity(employee)
        email = identity["employee_email"]
        if not email or email in taken:
            continue
        zero.setdefault(email, []).append(identity)
    for email, matches in zero.items():
        if len(matches) == 1:
            rows.append(
                {**matches[0], "total": 0, "total_cad": Decimal("0.00"), "count": 0}
            )
    return sorted(rows, key=lambda r: r["employee_name"].lower())


def sync_to_sheet(request, run, quiet=False):
    """
    Write ``run`` to the payroll Google Sheet and record the outcome on the
    run. A failure never undoes the run: HR sees the reason and can retry,
    or download the file instead.
    """
    if not sheets.is_configured():
        return False
    people = _run_people(run, _run_items(run))
    rows = sheet_rows(run, people, _scope(request.user))
    try:
        sheets.write_run(run, rows)
    except sheets.SheetSyncError as error:
        PayoutRun.objects.filter(pk=run.pk).update(sheet_error=str(error)[:500])
        messages.error(
            request,
            _("Could not update the payroll Google Sheet: %(reason)s")
            % {"reason": error},
        )
        return False
    except Exception:
        logger.exception("Payroll sheet sync failed for run %s", run.pk)
        PayoutRun.objects.filter(pk=run.pk).update(
            sheet_error="Unexpected error. Try again."
        )
        messages.error(
            request, _("Could not update the payroll Google Sheet. Try again.")
        )
        return False
    now = timezone.now()
    PayoutRun.objects.filter(pk=run.pk).update(sheet_synced_at=now, sheet_error="")
    run.sheet_synced_at, run.sheet_error = now, ""
    if not quiet:
        messages.success(request, _("The payroll Google Sheet is updated."))
    return True


@login_required
@permission_required(PAYROLL_PERM)
def payroll_run(request, run_id):
    """One run: who it pays, its expenses, sync, download, mark paid or cancel."""
    run = _get_run(request, run_id)
    items = _run_items(run)
    current = open_run()
    return render(
        request,
        "expense/payroll_run.html",
        {
            "run": run,
            "items": items,
            "people": _run_people(run, items),
            "today": timezone.localdate().isoformat(),
            "sheet": sheet_status(),
            # Only the newest run owns the sheet; an older one is history.
            "can_sync": run.status != PayoutRun.CANCELLED
            and (current is None or current.pk == run.pk)
            and not PayoutRun.objects.filter(pk__gt=run.pk)
            .exclude(status=PayoutRun.CANCELLED)
            .exists(),
        },
    )


@login_required
@permission_required(PAYROLL_PERM)
@require_POST
def payroll_sync(request, run_id):
    """Write the run to the payroll Google Sheet again (safe to repeat)."""
    run = _get_run(request, run_id)
    newer = (
        PayoutRun.objects.filter(pk__gt=run.pk)
        .exclude(status=PayoutRun.CANCELLED)
        .exists()
    )
    if run.status == PayoutRun.CANCELLED or newer:
        messages.error(
            request, _("Only the latest payroll run can be written to the sheet.")
        )
    elif not sheets.is_configured():
        messages.error(request, _("The payroll Google Sheet is not connected yet."))
    else:
        sync_to_sheet(request, run)
    return redirect("expense-payroll-run", run_id=run.pk)


def _sheet_rows_for_file(run, items, people):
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
            float(person["total_cad"]),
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
    The run as a file: one row per employee (and, in the Excel file, a second
    tab listing every expense). Every text cell is guarded so a vendor name
    cannot run as a spreadsheet formula.
    """
    if fmt not in ("xlsx", "csv"):
        raise Http404
    run = _get_run(request, run_id)
    if run.status == PayoutRun.CANCELLED:
        messages.error(request, _("A cancelled run cannot be downloaded."))
        return redirect("expense-payroll-run", run_id=run.pk)
    items = _run_items(run)
    summary, claims = _sheet_rows_for_file(run, items, _run_people(run, items))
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
        if paid_on < timezone.localtime(run.created_at).date():
            messages.error(
                request, _("The payment date cannot be before the run was prepared.")
            )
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
    # The amounts stay as they were; only the run's status changes in the sheet.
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
    # Payroll must stop reading the cancelled amounts: the sheet shows
    # CANCELLED and no rows, so every payroll lookup shows CHECK DATA.
    if run.sheet_synced_at:
        sync_to_sheet(request, run, quiet=True)
    return redirect("expense-payroll")


def active_payout(expense):
    """The run that holds this expense now (ready or paid), or None."""
    item = (
        expense.payout_items.filter(active=True).select_related("run").first()
        if expense.pk
        else None
    )
    return item.run if item else None

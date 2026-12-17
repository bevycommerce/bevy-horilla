"""
Archived employees: the list with each one's time in the archive, and the
page to keep, restore or delete one. Deleting follows employee/archive.py
and is logged with a reason.
"""

import logging
from datetime import date

from django.contrib import messages
from django.db import transaction
from django.db.models import ProtectedError
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from employee.archive import (
    RETENTION_DAYS,
    archived_on,
    deletion_blocks,
    outstanding_devices,
)
from employee.models import Employee, EmployeeArchive
from horilla.decorators import login_required, permission_required

logger = logging.getLogger(__name__)


def _is_last_superuser(employee):
    user = employee.employee_user_id
    # An archived superuser has no login, so deleting one never removes
    # the last working admin.
    if user is None or not user.is_superuser or not employee.is_active:
        return False
    return (
        Employee.objects.entire()
        .filter(is_active=True, employee_user_id__is_superuser=True)
        .exclude(pk=employee.pk)
        .count()
        == 0
    )


@login_required
@permission_required("employee.delete_employee")
def archived_employees(request):
    """Archived employees with how long each has been archived."""
    today = date.today()
    query = (request.GET.get("q") or "").strip()[:100]
    employees = Employee.objects.filter(is_active=False).select_related(
        "archive_record"
    )
    if query:
        employees = employees.filter(employee_first_name__icontains=query) | (
            employees.filter(employee_last_name__icontains=query)
            | employees.filter(email__icontains=query)
            | employees.filter(badge_id__icontains=query)
        )
    rows = []
    for employee in employees.order_by("employee_first_name", "employee_last_name"):
        record = getattr(employee, "archive_record", None)
        since = record.archived_on if record else today
        blocks = deletion_blocks(employee, today)
        rows.append(
            {
                "employee": employee,
                "archived_on": since,
                "days": (today - since).days,
                "can_delete": not blocks,
            }
        )
    rows.sort(key=lambda row: row["archived_on"], reverse=True)
    return render(
        request,
        "employee/archive/archived_list.html",
        {"rows": rows, "query": query, "retention_days": RETENTION_DAYS},
    )


@login_required
@permission_required("employee.delete_employee")
def archive_review(request, employee_id):
    """Keep, restore or delete one archived employee."""
    employee = (
        Employee.objects.filter(pk=employee_id, is_active=False)
        .select_related("employee_user_id")
        .first()
    )
    if employee is None:
        raise Http404
    errors = {}
    values = {}
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "restore":
            # Same row lock as the delete, so the two cannot overlap.
            with transaction.atomic():
                employee = (
                    Employee.objects.select_for_update(of=("self",))
                    .filter(pk=employee.pk, is_active=False)
                    .first()
                )
                if employee is not None:
                    employee.is_active = True
                    employee.save()
            if employee is None:
                messages.error(
                    request, _("This employee was already restored or deleted.")
                )
                return redirect("employee-archived")
            employee.sync_login_access()
            messages.success(request, _("Employee restored."))
            return redirect("employee-view-individual", obj_id=employee.pk)
        if action == "delete":
            values = {
                "reason": (request.POST.get("reason") or "").strip(),
                "confirm_name": (request.POST.get("confirm_name") or "").strip(),
            }
            blocks = deletion_blocks(employee)
            if not values["reason"]:
                errors["reason"] = _("Write why this employee is being deleted.")
            elif len(values["reason"]) > 1000:
                errors["reason"] = _("Maximum 1000 characters.")
            if values["confirm_name"].casefold() != employee.get_full_name().casefold():
                errors["confirm_name"] = _("Type the employee's full name exactly.")
            if employee.employee_user_id_id == request.user.pk:
                errors["general"] = _("You cannot delete your own employee profile.")
            elif _is_last_superuser(employee):
                errors["general"] = _("You can't delete the last superuser.")
            if not blocks and not errors:
                from employee.views import _delete_employees

                name = employee.get_full_name()
                deleted = 0
                try:
                    # Locks the row, checks the rule again, logs, deletes.
                    deleted = _delete_employees(
                        [employee], request.user, values["reason"]
                    )
                except ProtectedError as error:
                    names = sorted(
                        {
                            str(obj._meta.verbose_name).capitalize()
                            for obj in error.protected_objects
                        }
                    )
                    errors["general"] = _(
                        "Other records still use this employee: %(names)s."
                    ) % {"names": ", ".join(names)}
                else:
                    if not deleted:
                        messages.error(
                            request, _("This employee changed. Check the page again.")
                        )
                        return redirect("employee-archived")
                    logger.info(
                        "Archived employee %s deleted by user %s",
                        name,
                        request.user.pk,
                    )
                    messages.success(request, _("Employee deleted."))
                    return redirect("employee-archived")
        elif action != "keep":
            errors["general"] = _("Choose an action.")
        else:
            return redirect("employee-archived")

    since = archived_on(employee)
    if since is None:
        # Archived without a recorded date; start the count now so the list
        # and the rule agree.
        since = EmployeeArchive.objects.get_or_create(employee=employee)[0].archived_on
    today = date.today()
    blocks = deletion_blocks(employee, today)
    return render(
        request,
        "employee/archive/archive_review.html",
        {
            "employee": employee,
            "archived_on": since,
            "days": (today - since).days,
            "retention_days": RETENTION_DAYS,
            "blocks": blocks,
            "devices": outstanding_devices(employee),
            "errors": errors,
            "values": values,
        },
    )

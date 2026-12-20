"""
When an employee may be deleted.

Company rule: an employee is archived first, and deleted only after at least
RETENTION_DAYS days in the archive, once every device assigned to them has
been returned. Nothing is deleted automatically; a person with delete rights
does it by hand, with a reason (see views_archive.py).
"""

from datetime import date, timedelta

from django.apps import apps
from django.utils.translation import gettext as _

RETENTION_DAYS = 30


def archived_on(employee):
    """The day the employee was archived, or None if they are active."""
    if employee.is_active:
        return None
    from employee.models import EmployeeArchive

    record = EmployeeArchive.objects.filter(employee=employee).first()
    return record.archived_on if record else None


def outstanding_devices(employee):
    """Assets assigned to the employee and not yet returned."""
    if not apps.is_installed("asset"):
        return []
    from asset.models import AssetAssignment

    return list(
        AssetAssignment.objects.entire()
        .filter(assigned_to_employee_id=employee, return_date__isnull=True)
        .select_related("asset_id")
    )


def log_deletion(employee, user, reason):
    """
    Record who deleted the employee and why. Call it before the delete, in
    the same transaction: the archive date goes with the employee.
    """
    from employee.models import EmployeeDeletionLog

    return EmployeeDeletionLog.objects.create(
        employee_name=employee.get_full_name(),
        badge_id=employee.badge_id or "",
        email=employee.email or "",
        archived_on=archived_on(employee),
        reason=reason,
        deleted_by=user if user is not None and user.is_authenticated else None,
    )


def deletion_blocks(employee, today=None):
    """
    Reasons the employee cannot be deleted yet, as short sentences.
    An empty list means deletion is allowed.
    """
    today = today or date.today()
    if employee.is_active:
        return [
            _("Archive the employee first. Only archived employees can be deleted.")
        ]
    reasons = []
    since = archived_on(employee)
    if since is None:
        # Archived before the date was recorded: count from today.
        since = today
    opens = since + timedelta(days=RETENTION_DAYS)
    if today < opens:
        reasons.append(
            _(
                "Archived %(days)s days ago. Deletion opens after %(min)s days, on %(date)s."
            )
            % {
                "days": (today - since).days,
                "min": RETENTION_DAYS,
                "date": opens.strftime("%d %b %Y"),
            }
        )
    for assignment in outstanding_devices(employee):
        reasons.append(
            _("Device not returned: %(asset)s.") % {"asset": assignment.asset_id}
        )
    return reasons

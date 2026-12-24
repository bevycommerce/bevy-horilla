"""
The short details block in the header of an employee's page and of
My profile, following the Bevy People Operations design.
"""

from datetime import date

from django.apps import apps
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from employee.archive import outstanding_devices


def bevy_experience(joining_date, today=None):
    """Time since joining, as "2 years 4 months"; None without a date."""
    if not joining_date:
        return None
    today = today or date.today()
    if joining_date > today:
        return _("Starts on %(date)s") % {"date": joining_date.strftime("%d %b %Y")}
    return months_text(months_since(joining_date, today))


def months_text(months):
    """Whole months as "5 years 2 months"; None when not set."""
    if months is None:
        return None
    years, months = divmod(max(months, 0), 12)
    parts = []
    if years:
        parts.append(ngettext("%(n)d year", "%(n)d years", years) % {"n": years})
    if months or not years:
        parts.append(ngettext("%(n)d month", "%(n)d months", months) % {"n": months})
    return " ".join(parts)


def months_since(joining_date, today=None):
    """Whole months from the joining date to today (0 before it starts)."""
    if not joining_date:
        return 0
    today = today or date.today()
    months = (today.year - joining_date.year) * 12 + today.month - joining_date.month
    if today.day < joining_date.day:
        months -= 1
    return max(months, 0)


def total_experience(employee, joining_date, today=None):
    """Experience before Bevy plus time at Bevy; None until the first is set."""
    previous = getattr(employee, "previous_experience_months", None)
    if previous is None:
        return None
    return months_text(previous + months_since(joining_date, today))


def _device_text(devices):
    names = []
    for item in devices:
        asset = item.asset_id
        names.append(f"{asset.asset_name} · {asset.asset_tracking_id}")
    return ", ".join(names) or None


def can_see_devices(request, employee):
    """
    Same rule as the Asset tab on the profile (asset_accessibility):
    asset viewers, the employee's manager and the employee themself.
    """
    if not apps.is_installed("asset"):
        return False
    from asset.cbv.accessibility import asset_accessibility

    return asset_accessibility(request, employee)


def employee_summary(employee, request):
    """
    Context for employee/profile_details.html. Own profile shows the
    My profile rows, other employees show the HR view rows. The Assigned
    device row is shown only to people who may open the Asset tab.
    """
    viewer = request.user
    work = getattr(employee, "employee_work_info", None)

    def text(value):
        return str(value) if value else None

    position = getattr(work, "job_position_id", None)
    position = getattr(position, "job_position", None) or text(position)

    is_own = getattr(viewer, "employee_get", None) == employee
    show_devices = can_see_devices(request, employee)
    device = _device_text(outstanding_devices(employee)) if show_devices else None
    if is_own:
        rows = [
            (_("Department"), text(getattr(work, "department_id", None))),
            (_("Position"), position),
            (_("Reporting manager"), text(getattr(work, "reporting_manager_id", None))),
            (_("Work location"), getattr(work, "location", None) or None),
            (_("Education"), employee.qualification or None),
        ]
    else:
        rows = [
            (_("Department"), text(getattr(work, "department_id", None))),
            (_("Position"), position),
            (_("Employee type"), text(getattr(work, "employee_type_id", None))),
        ]
    if show_devices:
        rows.append((_("Assigned device"), device))
    return {
        "summary": {
            "rows": rows,
            "is_own": is_own,
            "experience": (
                bevy_experience(getattr(work, "date_joining", None)) if is_own else None
            ),
            "total_experience": (
                total_experience(employee, getattr(work, "date_joining", None))
                if is_own
                else None
            ),
            "can_edit": viewer.has_perm("employee.change_employee"),
        }
    }

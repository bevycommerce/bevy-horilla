"""
The short details block in the header of an employee's page and of
My profile, following the Bevy People Operations design.
"""

from datetime import date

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
    months = (today.year - joining_date.year) * 12 + today.month - joining_date.month
    if today.day < joining_date.day:
        months -= 1
    years, months = divmod(max(months, 0), 12)
    parts = []
    if years:
        parts.append(ngettext("%(n)d year", "%(n)d years", years) % {"n": years})
    if months or not years:
        parts.append(ngettext("%(n)d month", "%(n)d months", months) % {"n": months})
    return " ".join(parts)


def _device_text(devices):
    names = []
    for item in devices:
        asset = item.asset_id
        names.append(f"{asset.asset_name} · {asset.asset_tracking_id}")
    return ", ".join(names) or None


def employee_summary(employee, viewer):
    """
    Context for employee/profile_details.html. Own profile shows the
    My profile rows, other employees show the HR view rows.
    """
    work = getattr(employee, "employee_work_info", None)

    def text(value):
        return str(value) if value else None

    position = getattr(work, "job_position_id", None)
    position = getattr(position, "job_position", None) or text(position)

    is_own = getattr(viewer, "employee_get", None) == employee
    device = _device_text(outstanding_devices(employee))
    if is_own:
        rows = [
            (_("Department"), text(getattr(work, "department_id", None))),
            (_("Position"), position),
            (_("Reporting manager"), text(getattr(work, "reporting_manager_id", None))),
            (_("Work location"), getattr(work, "location", None) or None),
            (_("Education"), employee.qualification or None),
            (_("Assigned device"), device),
        ]
    else:
        rows = [
            (_("Department"), text(getattr(work, "department_id", None))),
            (_("Position"), position),
            (_("Employee type"), text(getattr(work, "employee_type_id", None))),
            (_("Assigned device"), device),
        ]
    return {
        "summary": {
            "rows": rows,
            "is_own": is_own,
            "experience": (
                bevy_experience(getattr(work, "date_joining", None)) if is_own else None
            ),
            "can_edit": viewer.has_perm("employee.change_employee"),
        }
    }

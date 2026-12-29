"""
Who sees whose sign in times and daily updates on Company Updates
(HR rule 2026-11-25).

- Super Admin (superuser) and HR Admin (permission
  daily_updates.manage_update_visibility, given through a Horilla permission
  group) see everyone and choose the settings.
- Everyone else sees colleagues whose setting is "Everyone", plus colleagues
  who chose them under "Selected people", plus themselves.
- With no setting, an employee is "Only Super Admin and HR Admin"
  (DEFAULT_VISIBILITY, HR request 2026-12-22), so employees and managers see
  only their own unless HR opens someone up.
"""

from daily_updates.models import (
    DEFAULT_VISIBILITY,
    VISIBLE_EVERYONE,
    VISIBLE_SELECTED,
    UpdateVisibility,
)

PERMISSION = "daily_updates.manage_update_visibility"


def is_admin(user):
    """Super Admin or HR Admin."""
    return bool(user and user.is_authenticated and (user.is_superuser or user.has_perm(PERMISSION)))


def hidden_from(user, viewer, employee_ids):
    """The ids in employee_ids whose sign in and updates user may not see. viewer is user's employee or None."""
    if is_admin(user):
        return set()
    viewer_id = getattr(viewer, "pk", None)
    ids = set(employee_ids)
    modes = {employee_id: DEFAULT_VISIBILITY for employee_id in ids}
    chosen_for = {}
    rows = UpdateVisibility.objects.filter(employee_id__in=list(ids)).prefetch_related("viewers")
    for row in rows:
        modes[row.employee_id] = row.mode
        if row.mode == VISIBLE_SELECTED:
            chosen_for[row.employee_id] = {person.pk for person in row.viewers.all()}
    hidden = set()
    for employee_id, mode in modes.items():
        if employee_id == viewer_id or mode == VISIBLE_EVERYONE:
            continue
        if mode == VISIBLE_SELECTED and viewer_id is not None and viewer_id in chosen_for.get(employee_id, ()):
            continue
        hidden.add(employee_id)
    return hidden


def can_see(user, viewer, employee_id):
    return employee_id not in hidden_from(user, viewer, [employee_id])

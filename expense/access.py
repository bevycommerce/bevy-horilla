"""
expense/access.py

Which employees' expenses an HR user may see or decide.

With company-scoped permissions on, a group grant counts only in the company
it was given for (base.auth_backends.CompanyScopedBackend). Expense rows are
not company-filtered by their manager, so the expense pages limit HR rows here:
to the employee's company, when the user holds the permission in that company
and that company is the one selected in the switcher (or one of theirs under
"All my companies"). Employees without a company stay visible, as they do
across Horilla.
"""

from django.db.models import Q

from base.auth_backends import company_scoped_active
from horilla.horilla_middlewares import get_selected_company

COMPANY_PATH = "employee_id__employee_work_info__company_id"


def hr_company_scope(user, *codenames):
    """
    The companies whose expenses ``user`` may handle with any of the expense
    permissions ``codenames``: None means every company, an empty set none.
    """
    if user.is_superuser:
        return None
    if not company_scoped_active():
        return None if any(user.has_perm(f"expense.{c}") for c in codenames) else set()

    from base.models import CompanyGroupAssignment

    direct = user.user_permissions.filter(
        content_type__app_label="expense", codename__in=codenames
    ).exists()
    granted = (
        None
        if direct
        else set(
            CompanyGroupAssignment.objects.filter(
                user=user,
                group__permissions__content_type__app_label="expense",
                group__permissions__codename__in=codenames,
            ).values_list("company_id", flat=True)
        )
    )

    selected = get_selected_company()
    if selected in (None, "", "all"):
        return granted
    try:
        selected = int(selected)
    except (TypeError, ValueError):
        return set()
    return {selected} if granted is None or selected in granted else set()


def within_scope(queryset, scope):
    """Limit an Expense queryset to the companies in ``scope``."""
    if scope is None:
        return queryset
    if not scope:
        return queryset.none()
    return queryset.filter(
        Q(**{f"{COMPANY_PATH}__in": scope}) | Q(**{f"{COMPANY_PATH}__isnull": True})
    )

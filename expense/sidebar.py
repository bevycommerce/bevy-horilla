"""
expense/sidebar.py
"""

from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

MENU = _("Expenses")
IMG_SRC = "images/ui/expense.svg"

SUBMENUS = [
    {
        "menu": _("Submit Expense"),
        "redirect": reverse_lazy("expense-submit"),
    },
    {
        "menu": _("My Expenses"),
        "redirect": reverse_lazy("expense-mine"),
    },
    {
        "menu": _("Expense Log"),
        "redirect": reverse_lazy("expense-log"),
    },
    {
        "menu": _("Review Expenses"),
        "redirect": reverse_lazy("expense-review"),
        "accessibility": "expense.sidebar.review_accessibility",
    },
    {
        "menu": _("Payroll Handoff"),
        "redirect": reverse_lazy("expense-payroll"),
        "accessibility": "expense.sidebar.review_accessibility",
    },
]


def review_accessibility(request, submenu, user_perms, *args, **kwargs):
    """Only HR who may approve or reject expenses see the review queue."""
    return request.user.has_perm("expense.change_expense")

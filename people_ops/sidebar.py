"""
people_ops/sidebar.py
"""

from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _

MENU = _("People Ops")
IMG_SRC = "images/ui/people_ops.svg"

SUBMENUS = [
    {
        "menu": _("Overview"),
        "redirect": reverse_lazy("people-ops"),
    },
    {
        "menu": _("Insurance Claims"),
        "redirect": reverse_lazy("people-ops-insurance"),
        "accessibility": "people_ops.sidebar.insurance_accessibility",
    },
]


def insurance_accessibility(request, submenu, user_perms, *args, **kwargs):
    """Shown once HR has saved the insurance portal link."""
    from people_ops.models import PeopleOpsSettings

    return bool(PeopleOpsSettings.load().insurance_portal_url)

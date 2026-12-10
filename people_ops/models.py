"""
people_ops/models.py
"""

from django.db import models
from django.utils.translation import gettext_lazy as _


class PeopleOpsSettings(models.Model):
    """
    The People Ops page's settings, kept in one row so HR can change them in
    Horilla without a deploy.
    """

    insurance_portal_url = models.URLField(
        blank=True,
        default="",
        verbose_name=_("Insurance claims portal link"),
        help_text=_("The Google insurance dashboard link employees open."),
    )
    updated_by_name = models.CharField(max_length=150, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("People Ops settings")
        verbose_name_plural = _("People Ops settings")

    def __str__(self):
        return "People Ops settings"

    @classmethod
    def load(cls):
        """The one settings row, created empty the first time."""
        settings, _created = cls.objects.get_or_create(pk=1)
        return settings

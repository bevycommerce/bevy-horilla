from django.apps import AppConfig
from django.conf import settings


class PeopleOpsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "people_ops"
    verbose_name = "People Ops"

    def ready(self):
        # List "Can change People Ops settings" on the permission screens.
        if "people_ops" not in settings.APPS:
            settings.APPS.append("people_ops")
        super().ready()

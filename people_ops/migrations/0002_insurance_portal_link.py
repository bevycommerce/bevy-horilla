from django.db import migrations

INSURANCE_PORTAL = "https://www.bilil.net:7090/"


def set_link(apps, schema_editor):
    """Start with the company's insurance portal, unless HR already set one."""
    Settings = apps.get_model("people_ops", "PeopleOpsSettings")
    settings, _created = Settings.objects.get_or_create(pk=1)
    if not settings.insurance_portal_url:
        settings.insurance_portal_url = INSURANCE_PORTAL
        settings.save(update_fields=["insurance_portal_url"])


class Migration(migrations.Migration):
    dependencies = [("people_ops", "0001_initial")]

    operations = [migrations.RunPython(set_link, migrations.RunPython.noop)]

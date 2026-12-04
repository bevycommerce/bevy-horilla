"""
Data only: the seeded guided tours name the product "Horilla" (for example
"Welcome to Horilla"). Show "Bevy HR" instead. Tour titles and descriptions
are changed in place; no table or column changes.
"""

from django.db import migrations

# "Horilla HR" first, so it does not become "Bevy HR HR".
REPLACEMENTS = (("Horilla HR", "Bevy HR"), ("Horilla", "Bevy HR"))


def _bevy(text):
    for old, new in REPLACEMENTS:
        text = text.replace(old, new)
    return text


def rename(apps, schema_editor):
    for model_name in ("Tour", "TourStep"):
        model = apps.get_model("horilla_tour", model_name)
        for obj in model.objects.filter(title__contains="Horilla") | model.objects.filter(
            description__contains="Horilla"
        ):
            obj.title = _bevy(obj.title)
            obj.description = _bevy(obj.description)
            obj.save(update_fields=["title", "description"])


class Migration(migrations.Migration):

    dependencies = [
        ("horilla_tour", "0088_alter_tour_is_active_alter_tourprogress_is_active_and_more"),
    ]

    operations = [
        migrations.RunPython(rename, migrations.RunPython.noop),
    ]

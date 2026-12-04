"""
Data only: the seeded guided tours name the product "Horilla" (for example
"Welcome to Horilla"). Show "Bevy HR" instead. Only the known seeded sentences
in tour titles and descriptions are changed; no table or column changes.
"""

from django.db import migrations

# Only the seeded tour sentences are changed, so tours or links that admins wrote
# themselves stay as they are.
PHRASES = (
    ("Welcome to Horilla", "Welcome to Bevy HR"),
    ("A quick look at your Horilla home dashboard", "A quick look at your Bevy HR home dashboard"),
    ("as your team uses Horilla", "as your team uses Bevy HR"),
    ("Horilla supports multiple companies", "Bevy HR supports multiple companies"),
    ("company profile in Horilla", "company profile in Bevy HR"),
    ("Everything in Horilla", "Everything in Bevy HR"),
    ("registered in Horilla", "registered in Bevy HR"),
    ("Horilla will automatically assign", "Bevy HR will automatically assign"),
    ("Horilla comes with common defaults", "Bevy HR comes with common defaults"),
    ("Horilla calculates gross pay", "Bevy HR calculates gross pay"),
)


def _bevy(text):
    for old, new in PHRASES:
        # "Horilla HR" must not become "Bevy HR HR"
        text = text.replace(old.replace("Horilla", "Horilla HR"), new)
        text = text.replace(old, new)
    return text


def rename(apps, schema_editor):
    for model_name in ("Tour", "TourStep"):
        model = apps.get_model("horilla_tour", model_name)
        for obj in model.objects.filter(title__contains="Horilla") | model.objects.filter(
            description__contains="Horilla"
        ):
            title, description = _bevy(obj.title), _bevy(obj.description)
            if (title, description) != (obj.title, obj.description):
                obj.title, obj.description = title, description
                obj.save(update_fields=["title", "description"])


class Migration(migrations.Migration):

    dependencies = [
        ("horilla_tour", "0088_alter_tour_is_active_alter_tourprogress_is_active_and_more"),
    ]

    operations = [
        migrations.RunPython(rename, migrations.RunPython.noop),
    ]

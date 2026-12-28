from django.db import migrations, models


def mark_earlier_holds(apps, schema_editor):
    """
    Claims already held in an open run keep their hold: before this field,
    a claim out of the run and not sent back to review since was held.
    """
    PayoutRunItem = apps.get_model("expense", "PayoutRunItem")
    ExpenseReview = apps.get_model("expense", "ExpenseReview")
    items = PayoutRunItem.objects.filter(active=False, run__status="prepared")
    for item in items.select_related("run"):
        undone = ExpenseReview.objects.filter(
            expense_id=item.expense_id,
            action="unapproved",
            created_at__gte=item.run.created_at,
        )
        if not undone.exists():
            item.held_at = item.run.created_at
            item.save(update_fields=["held_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("expense", "0005_payroll_checks"),
    ]

    operations = [
        migrations.AddField(
            model_name="payoutrunitem",
            name="held_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(mark_earlier_holds, migrations.RunPython.noop),
    ]

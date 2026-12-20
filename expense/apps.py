from django.apps import AppConfig
from django.conf import settings


class ExpenseConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "expense"
    verbose_name = "Expense Submission"

    def ready(self):
        # List the expense permissions on Settings → User Group / Employee
        # Permissions, so HR can be given review and payroll rights there.
        if "expense" not in settings.APPS:
            settings.APPS.append("expense")
        # Only "Expense" matters there (view = see everyone, change = review
        # and run payroll); the helper tables would only confuse.
        for model in (
            "expensecategory",
            "expenseproof",
            "expensereview",
            "payoutrun",
            "payoutrunitem",
        ):
            if model not in settings.NO_PERMISSION_MODALS:
                settings.NO_PERMISSION_MODALS.append(model)
        super().ready()

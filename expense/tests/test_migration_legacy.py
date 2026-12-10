"""
Migration 0002 marks every expense that already exists as "legacy", so the
review queue (and any later sync) never picks up old expenses. Expenses created
after the migration start as "submitted".
"""

from datetime import date

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class LegacyBackfillTests(TransactionTestCase):
    before = [("expense", "0001_initial")]
    after = [("expense", "0002_expense_status_expensereview")]

    def setUp(self):
        # Registered before the downgrade, so the schema comes back even if
        # the rest of setUp fails (tearDown would not run then).
        self.addCleanup(self.migrate_to_latest)
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        old_apps = executor.loader.project_state(self.before).apps
        Employee = old_apps.get_model("employee", "Employee")
        Expense = old_apps.get_model("expense", "Expense")
        employee = Employee.objects.create(
            employee_first_name="Old",
            employee_last_name="Timer",
            email="old-timer@test.horilla",
            phone="1",
        )
        self.old_id = Expense.objects.create(
            employee_id=employee,
            expense_date=date(2026, 11, 1),
            vendor="Old",
            description="Before the workflow",
            amount=10,
        ).pk
        self.employee_id = employee.pk

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.after)
        self.new_apps = executor.loader.project_state(self.after).apps

    @staticmethod
    def migrate_to_latest():
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_existing_rows_become_legacy_and_new_rows_are_submitted(self):
        Expense = self.new_apps.get_model("expense", "Expense")
        self.assertEqual(Expense.objects.get(pk=self.old_id).status, "legacy")
        new = Expense.objects.create(
            employee_id_id=self.employee_id,
            expense_date=date(2026, 12, 1),
            vendor="New",
            description="After",
            amount=20,
        )
        self.assertEqual(new.status, "submitted")

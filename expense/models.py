"""
expense/models.py
"""

import os
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from employee.models import Employee


def proof_upload_path(instance, filename):
    """
    Keep the original extension, replace the name so uploads never clash.
    """
    ext = os.path.splitext(filename)[1].lower()
    return f"expense/proofs/{uuid4().hex}{ext}"


class Expense(models.Model):
    """
    One submitted expense
    """

    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    # Paid out in a payroll run that HR marked as paid.
    PAID = "paid"
    # Recorded before the review workflow existed; never reviewed or sent on.
    LEGACY = "legacy"
    STATUS_CHOICES = [
        (SUBMITTED, _("Submitted")),
        (APPROVED, _("Approved")),
        (REJECTED, _("Rejected")),
        (PAID, _("Paid")),
        (LEGACY, _("Recorded before review")),
    ]
    EDITABLE_STATUSES = (SUBMITTED, REJECTED)

    employee_id = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="employee_expenses",
        verbose_name=_("Employee"),
    )
    expense_date = models.DateField(verbose_name=_("Expense Date"))
    vendor = models.CharField(max_length=150, verbose_name=_("Vendor / Company"))
    description = models.CharField(
        max_length=500, verbose_name=_("Description of Expense")
    )
    amount = models.PositiveIntegerField(
        verbose_name=_("Expense Amount (Local Currency)")
    )
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default=SUBMITTED,
        db_index=True,
        verbose_name=_("Status"),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        verbose_name = _("Expense")
        verbose_name_plural = _("Expenses")

    def __str__(self):
        return f"{self.employee_id} {self.expense_date} {self.vendor} {self.amount}"

    @property
    def is_editable(self):
        """The employee may still change it: not yet approved, and not legacy."""
        return self.status in self.EDITABLE_STATUSES

    def snapshot(self):
        """The fields as they are now, kept with each review history entry."""
        return {
            "expense_date": self.expense_date.isoformat(),
            "vendor": self.vendor,
            "description": self.description,
            "amount": self.amount,
            "proof_ids": sorted(self.proofs.values_list("id", flat=True)),
        }

    def current_revision(self):
        """
        Id of the latest history entry. Every edit and decision adds one, so a
        form that sends back an older value was opened before that change.
        """
        return self.reviews.order_by("-id").values_list("id", flat=True).first() or 0


class ExpenseProof(models.Model):
    """
    A proof of purchase file of an expense
    """

    expense = models.ForeignKey(
        Expense, on_delete=models.CASCADE, related_name="proofs"
    )
    file = models.FileField(upload_to=proof_upload_path)
    original_name = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.original_name


class ExpenseReview(models.Model):
    """
    One step in an expense's history: submitted, edited, resubmitted, approved
    or rejected. Rows are only ever added, never changed or deleted, so earlier
    review notes and the values HR saw at each step are kept.
    """

    SUBMITTED = "submitted"
    EDITED = "edited"
    RESUBMITTED = "resubmitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    PAID = "paid"
    ACTION_CHOICES = [
        (SUBMITTED, _("Submitted")),
        (EDITED, _("Edited")),
        (RESUBMITTED, _("Resubmitted")),
        (APPROVED, _("Approved")),
        (REJECTED, _("Rejected")),
        (PAID, _("Paid")),
    ]

    # PROTECT: an expense with review history cannot be deleted, so the
    # history cannot disappear with it.
    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, related_name="reviews"
    )
    action = models.CharField(max_length=12, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="expense_reviews",
    )
    # Who acted, as their name read when they acted: kept if the account is
    # later deleted and ``actor`` is cleared.
    actor_name = models.CharField(max_length=150, blank=True, default="")
    note = models.TextField(blank=True, default="")
    snapshot = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.expense_id} {self.action}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("Expense review history is append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Expense review history is append-only.")


class PayoutRun(models.Model):
    """
    One payroll handoff: the approved expenses HR sends to payroll together.

    Preparing a run reserves its expenses, so no other run can take them.
    HR downloads the run's sheet for the salary workbook, and marks the run
    paid once the money is sent; its expenses then become Paid. A run not yet
    paid can be cancelled, which frees its expenses for a later run.
    """

    PREPARED = "prepared"
    PAID = "paid"
    CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (PREPARED, _("Ready for payroll")),
        (PAID, _("Paid")),
        (CANCELLED, _("Cancelled")),
    ]

    period_start = models.DateField(verbose_name=_("Period from"))
    period_end = models.DateField(verbose_name=_("Period to"))
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=PREPARED, db_index=True
    )
    # Totals as prepared, kept after a cancellation frees the expenses.
    expense_count = models.PositiveIntegerField(default=0)
    employee_count = models.PositiveIntegerField(default=0)
    total_amount = models.PositiveBigIntegerField(default=0)
    # Payroll pays in CAD: HR enters the rate when preparing the run, and it
    # stays fixed, so a paid run is never recalculated.
    cad_rate = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        verbose_name=_("Local currency per 1 CAD"),
    )
    total_cad = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
    )
    created_by_name = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    # First download of the payroll sheet: after it, payroll may already hold
    # these amounts, so cancelling asks HR to confirm.
    downloaded_at = models.DateTimeField(null=True, blank=True)

    paid_on = models.DateField(null=True, blank=True, verbose_name=_("Paid on"))
    payment_reference = models.CharField(max_length=100, blank=True, default="")
    closed_by_name = models.CharField(max_length=150, blank=True, default="")
    closed_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=300, blank=True, default="")
    # When the run was last sent to the payroll Google Sheet; an error means
    # that attempt is not known to have finished.
    sheet_synced_at = models.DateTimeField(null=True, blank=True)
    sheet_error = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["-id"]
        verbose_name = _("Payroll run")
        verbose_name_plural = _("Payroll runs")
        constraints = [
            # The database itself refuses a second open run, even when two
            # people create one at the same moment.
            models.UniqueConstraint(
                fields=["status"],
                condition=models.Q(status="prepared"),
                name="one_prepared_payout_run",
            )
        ]

    def __str__(self):
        return self.code

    @property
    def handed_off(self):
        """Payroll may already hold these amounts (downloaded or synced)."""
        return bool(self.downloaded_at or self.sheet_synced_at)

    @property
    def code(self):
        """The run ID shown to HR and written in every sheet row."""
        return f"EXP-{self.period_end:%Y%m}-{self.pk:04d}"


class PayoutRunItem(models.Model):
    """
    One expense in a payroll run, with who it pays as they were when the run
    was prepared. ``active`` is cleared when the run is cancelled; an expense
    can be in only one active run, which the database enforces.
    """

    run = models.ForeignKey(PayoutRun, on_delete=models.PROTECT, related_name="items")
    expense = models.ForeignKey(
        Expense, on_delete=models.PROTECT, related_name="payout_items"
    )
    active = models.BooleanField(default=True)
    amount = models.PositiveIntegerField()
    employee = models.ForeignKey(
        Employee, on_delete=models.PROTECT, related_name="expense_payout_items"
    )
    employee_name = models.CharField(max_length=300)
    employee_badge = models.CharField(max_length=50, blank=True, default="")
    employee_email = models.CharField(max_length=254, blank=True, default="")

    class Meta:
        ordering = ["employee_name", "expense__expense_date", "expense_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["expense"],
                condition=models.Q(active=True),
                name="expense_in_one_active_payout_run",
            )
        ]

    def __str__(self):
        return f"{self.run_id} {self.expense_id}"

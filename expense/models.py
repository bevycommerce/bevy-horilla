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
    # Recorded before the review workflow existed; never reviewed or sent on.
    LEGACY = "legacy"
    STATUS_CHOICES = [
        (SUBMITTED, _("Submitted")),
        (APPROVED, _("Approved")),
        (REJECTED, _("Rejected")),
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
    ACTION_CHOICES = [
        (SUBMITTED, _("Submitted")),
        (EDITED, _("Edited")),
        (RESUBMITTED, _("Resubmitted")),
        (APPROVED, _("Approved")),
        (REJECTED, _("Rejected")),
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

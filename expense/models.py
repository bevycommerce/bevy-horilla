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


class ExpenseCategory(models.Model):
    """
    What an expense was for (Lunch / Meals, Travel...). A "subscription"
    category also asks for the plan and the billing cycle.
    """

    GENERAL = "general"
    SUBSCRIPTION = "subscription"
    KIND_CHOICES = [
        (GENERAL, _("General")),
        (SUBSCRIPTION, _("Subscription")),
    ]

    name = models.CharField(max_length=80, unique=True, verbose_name=_("Name"))
    kind = models.CharField(
        max_length=20, choices=KIND_CHOICES, default=GENERAL, verbose_name=_("Kind")
    )
    is_active = models.BooleanField(default=True, verbose_name=_("Active"))
    sequence = models.PositiveSmallIntegerField(default=0, verbose_name=_("Order"))

    class Meta:
        ordering = ["sequence", "name"]
        verbose_name = _("Expense Category")
        verbose_name_plural = _("Expense Categories")

    def __str__(self):
        return self.name


class Expense(models.Model):
    """
    One expense. A draft is seen only by its employee; submitting sends it to
    HR review.
    """

    DRAFT = "draft"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    # Recorded before the review workflow existed; never reviewed or sent on.
    LEGACY = "legacy"
    STATUS_CHOICES = [
        (DRAFT, _("Draft")),
        (SUBMITTED, _("Submitted")),
        (APPROVED, _("Approved")),
        (REJECTED, _("Rejected")),
        (LEGACY, _("Recorded before review")),
    ]
    EDITABLE_STATUSES = (DRAFT, SUBMITTED, REJECTED)

    CURRENCY_CHOICES = [
        ("BDT", "BDT"),
        ("PKR", "PKR"),
        ("USD", "USD"),
        ("CAD", "CAD"),
    ]
    MONTHLY = "monthly"
    YEARLY = "yearly"
    ONE_TIME = "one_time"
    BILLING_CHOICES = [
        (MONTHLY, _("Monthly")),
        (YEARLY, _("Yearly")),
        (ONE_TIME, _("One time")),
    ]

    employee_id = models.ForeignKey(
        Employee,
        on_delete=models.PROTECT,
        related_name="employee_expenses",
        verbose_name=_("Employee"),
    )
    category = models.ForeignKey(
        ExpenseCategory,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="expenses",
        verbose_name=_("Category"),
    )
    expense_date = models.DateField(verbose_name=_("Expense Date"))
    vendor = models.CharField(max_length=150, verbose_name=_("Vendor / Company"))
    description = models.CharField(
        max_length=500, verbose_name=_("Description of Expense")
    )
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name=_("Expense Amount (Local Currency)"),
    )
    # Blank only on expenses recorded before the currency was asked.
    currency = models.CharField(
        max_length=3, choices=CURRENCY_CHOICES, blank=True, verbose_name=_("Currency")
    )
    plan = models.CharField(max_length=80, blank=True, verbose_name=_("Plan"))
    billing_cycle = models.CharField(
        max_length=10,
        choices=BILLING_CHOICES,
        blank=True,
        verbose_name=_("Billing Cycle"),
    )
    reference = models.CharField(
        max_length=200, blank=True, verbose_name=_("Reference / Prior Approval")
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
    def claim_id(self):
        """Short id people can quote, like EXP-0042."""
        return f"EXP-{self.pk:04d}" if self.pk else ""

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
            "category": self.category.name if self.category_id else "",
            "amount": str(self.amount),
            "currency": self.currency,
            "plan": self.plan,
            "billing_cycle": self.billing_cycle,
            "reference": self.reference,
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

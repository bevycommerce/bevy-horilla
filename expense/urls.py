from django.urls import path

from expense import payroll, views

urlpatterns = [
    path("submit/", views.expense_submit, name="expense-submit"),
    path("mine/", views.expense_mine, name="expense-mine"),
    path("log/", views.expense_log, name="expense-log"),
    path("review/", views.expense_review, name="expense-review"),
    path("<int:expense_id>/", views.expense_detail, name="expense-detail"),
    path("<int:expense_id>/edit/", views.expense_edit, name="expense-edit"),
    path("<int:expense_id>/decide/", views.expense_decide, name="expense-decide"),
    path(
        "<int:expense_id>/delete/",
        views.expense_delete_draft,
        name="expense-delete-draft",
    ),
    path("payroll/", payroll.payroll_home, name="expense-payroll"),
    path("payroll/prepare/", payroll.payroll_prepare, name="expense-payroll-prepare"),
    path("payroll/<int:run_id>/", payroll.payroll_run, name="expense-payroll-run"),
    path(
        "payroll/<int:run_id>/download.<str:fmt>",
        payroll.payroll_export,
        name="expense-payroll-export",
    ),
    path(
        "payroll/<int:run_id>/hold/",
        payroll.payroll_hold,
        name="expense-payroll-hold",
    ),
    path(
        "payroll/<int:run_id>/add/",
        payroll.payroll_add_new,
        name="expense-payroll-add",
    ),
    path(
        "payroll/<int:run_id>/sync/",
        payroll.payroll_sync,
        name="expense-payroll-sync",
    ),
    path(
        "payroll/<int:run_id>/paid/",
        payroll.payroll_mark_paid,
        name="expense-payroll-paid",
    ),
    path(
        "payroll/<int:run_id>/cancel/",
        payroll.payroll_cancel,
        name="expense-payroll-cancel",
    ),
]

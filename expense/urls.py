from django.urls import path

from expense import views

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
]

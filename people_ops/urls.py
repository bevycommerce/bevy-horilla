from django.urls import path

from people_ops import views

urlpatterns = [
    path("", views.overview, name="people-ops"),
    path("insurance/", views.insurance, name="people-ops-insurance"),
    path("settings/", views.save_settings, name="people-ops-settings"),
]

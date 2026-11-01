from django.urls import path

from . import views

urlpatterns = [
    path("auth/register/", views.register),
    path("auth/login/", views.login),
    path("auth/google/", views.google_login),
    path("auth/password-reset/request/", views.request_password_reset),
    path("auth/password-reset/confirm/", views.confirm_password_reset),
    path("host/me/", views.me),
    path("host/onboarding/", views.complete_onboarding),
    path("host/payout/", views.set_payout),
    path("host/payout/resolve/", views.resolve_account),
    path("host/payout/banks/", views.payout_banks),
]

from unittest import mock
import re

import pytest
from django.core import mail
from django.test import override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from hosts.models import PasswordResetOTP
from hosts.utils import normalize_phone
from payments.paystack import PaystackError


def test_normalize_phone():
    assert normalize_phone("0801 234 5678") == "2348012345678"
    assert normalize_phone("+234 801 234 5678") == "2348012345678"
    assert normalize_phone("8012345678") == "2348012345678"
    with pytest.raises(ValueError):
        normalize_phone("123")


@pytest.mark.django_db
def test_register_without_whatsapp_then_login():
    client = APIClient()
    resp = client.post(
        "/api/auth/register/",
        {"name": "Tunde", "email": "Tunde@Example.com", "password": "a-strong-pass-77", "accepted_terms": True},
        format="json",
    )
    assert resp.status_code == 201, resp.content
    assert resp.data["host"]["whatsapp_number"] == ""
    assert resp.data["host"]["needs_onboarding"] is True
    assert resp.data["host"]["payout_ready"] is False

    login = client.post("/api/auth/login/", {"email": "tunde@example.com", "password": "a-strong-pass-77"}, format="json")
    assert login.status_code == 200
    bad = client.post("/api/auth/login/", {"email": "tunde@example.com", "password": "nope"}, format="json")
    assert bad.status_code == 400


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_password_reset_requires_email_otp_and_revokes_existing_session(host_client, host):
    mail.outbox.clear()
    token = Token.objects.get(user=host.user)
    request = APIClient().post(
        "/api/auth/password-reset/request/",
        {"email": host.user.email},
        format="json",
    )

    assert request.status_code == 202
    assert "If an account exists" in request.data["detail"]
    assert len(mail.outbox) == 1
    code = re.search(r"\b(\d{6})\b", mail.outbox[0].body).group(1)
    reset_record = host.user.password_reset_otp
    assert reset_record.code_digest != code
    assert reset_record.attempts == 0

    response = APIClient().post(
        "/api/auth/password-reset/confirm/",
        {
            "email": host.user.email,
            "code": code,
            "password": "Stronger-pass-928!",
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    assert not Token.objects.filter(pk=token.pk).exists()
    assert not PasswordResetOTP.objects.filter(user=host.user).exists()
    assert APIClient().post(
        "/api/auth/login/",
        {"email": host.user.email, "password": "a-strong-pass-77"},
        format="json",
    ).status_code == 400
    assert APIClient().post(
        "/api/auth/login/",
        {"email": host.user.email, "password": "Stronger-pass-928!"},
        format="json",
    ).status_code == 200


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_password_reset_hides_unknown_emails_and_rejects_invalid_otp(host):
    mail.outbox.clear()
    client = APIClient()
    known = client.post(
        "/api/auth/password-reset/request/",
        {"email": host.user.email},
        format="json",
    )
    unknown = client.post(
        "/api/auth/password-reset/request/",
        {"email": "nobody@example.com"},
        format="json",
    )
    assert known.status_code == unknown.status_code == 202
    assert known.data == unknown.data
    assert len(mail.outbox) == 1

    issued_code = re.search(r"\b(\d{6})\b", mail.outbox[0].body).group(1)
    invalid_code = "000001" if issued_code == "000000" else "000000"
    invalid = client.post(
        "/api/auth/password-reset/confirm/",
        {"email": host.user.email, "code": invalid_code, "password": "Stronger-pass-928!"},
        format="json",
    )
    assert invalid.status_code == 400
    assert "invalid or has expired" in invalid.data["detail"]
    assert host.user.password_reset_otp.attempts == 1


@pytest.mark.django_db
def test_register_rejects_duplicates_weak_passwords_and_missing_terms():
    client = APIClient()
    base = {"name": "A", "email": "a@example.com", "password": "a-strong-pass-77", "accepted_terms": True}
    assert client.post("/api/auth/register/", base, format="json").status_code == 201
    assert client.post("/api/auth/register/", base, format="json").status_code == 400
    assert client.post("/api/auth/register/", {**base, "email": "b@example.com", "password": "123"}, format="json").status_code == 400
    assert client.post("/api/auth/register/", {**base, "email": "c@example.com", "accepted_terms": False}, format="json").status_code == 400


@pytest.mark.django_db
def test_google_login_creates_then_reuses_account():
    client = APIClient()
    info = {"aud": "test-client-id", "email": "g@example.com", "email_verified": "true", "name": "Gift"}
    fake = mock.Mock(ok=True)
    fake.json.return_value = info
    with mock.patch("hosts.views.requests.get", return_value=fake):
        first = client.post("/api/auth/google/", {"id_token": "tok"}, format="json")
        second = client.post("/api/auth/google/", {"id_token": "tok"}, format="json")
    assert first.status_code == 201 and first.data["created"] is True
    assert second.status_code == 200 and second.data["created"] is False

    info["aud"] = "someone-elses-client"
    with mock.patch("hosts.views.requests.get", return_value=fake):
        assert client.post("/api/auth/google/", {"id_token": "tok"}, format="json").status_code == 400


@pytest.mark.django_db
def test_onboarding_and_payout_flow():
    client = APIClient()
    reg = client.post(
        "/api/auth/register/",
        {"name": "Ngozi", "email": "n@example.com", "password": "a-strong-pass-77", "accepted_terms": True},
        format="json",
    )
    client.credentials(HTTP_AUTHORIZATION=f"Token {reg.data['token']}")

    done = client.post("/api/host/onboarding/", {"business_name": "Ngozi Fitness", "host_type": "fitness"}, format="json")
    assert done.status_code == 200 and done.data["needs_onboarding"] is False

    draft = {"title": "Yoga", "price": "5000", "capacity": 10, "mode": "online", "is_published": False}
    assert client.post("/api/host/classes/", draft, format="json").status_code == 201

    # Paid class cannot be published until payout details exist
    blocked = client.post("/api/host/classes/", {**draft, "title": "Yoga 2", "is_published": True}, format="json")
    assert blocked.status_code == 400 and "payout" in str(blocked.data).lower()

    with mock.patch("payments.paystack.resolve_account_name", return_value="Ngozi Okafor"), mock.patch(
        "payments.paystack.create_subaccount", return_value="ACCT_123"
    ):
        ok = client.post("/api/host/payout/", {"bank_code": "058", "account_number": "0123456789"}, format="json")
    assert ok.status_code == 200 and ok.data["payout_ready"] is True
    assert ok.data["account_name"] == "Ngozi Okafor"

    published = client.post("/api/host/classes/", {**draft, "title": "Yoga 3", "is_published": True}, format="json")
    assert published.status_code == 201


@pytest.mark.django_db
def test_payout_account_resolution_and_confirmation(host_client, host):
    host.paystack_subaccount_code = ""
    host.save(update_fields=["paystack_subaccount_code"])

    with mock.patch("payments.paystack.resolve_account_name", return_value="Ngozi Okafor"):
        resolve = host_client.post(
            "/api/host/payout/resolve/",
            {"bank_code": "058", "account_number": "0123456789"},
            format="json",
        )
    assert resolve.status_code == 200
    assert resolve.data["account_name"] == "Ngozi Okafor"

    with mock.patch("payments.paystack.resolve_account_name", return_value="Ngozi Okafor") as resolve, mock.patch(
        "payments.paystack.create_subaccount", return_value="ACCT_123"
    ):
        payout = host_client.post(
            "/api/host/payout/",
            {"bank_code": "058", "account_number": "0123456789"},
            format="json",
        )
    assert payout.status_code == 200
    assert payout.data["account_name"] == "Ngozi Okafor"
    assert payout.data["payout_ready"] is True
    assert payout.data["payout_bank_code"] == "058"
    assert payout.data["payout_account_last4"] == "6789"
    assert resolve.call_count == 1


@pytest.mark.django_db
def test_host_can_update_profile_and_email(host_client, host):
    response = host_client.patch(
        "/api/host/me/",
        {
            "business_name": "Ada Learning Studio",
            "email": "ada-new@example.com",
            "whatsapp_number": "+234 803 222 3344",
            "host_type": "tutor",
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    host.refresh_from_db()
    host.user.refresh_from_db()
    assert host.business_name == "Ada Learning Studio"
    assert host.user.email == "ada-new@example.com"
    assert host.user.username == "ada-new@example.com"
    assert host.whatsapp_number == "2348032223344"
    assert response.data["email"] == "ada-new@example.com"


@pytest.mark.django_db
def test_host_cannot_change_email_to_another_account(host_client, host):
    from django.contrib.auth import get_user_model

    get_user_model().objects.create_user(username="taken@example.com", email="taken@example.com", password="pass")
    response = host_client.patch("/api/host/me/", {"email": "taken@example.com"}, format="json")

    assert response.status_code == 400
    assert "email" in response.data


@pytest.mark.django_db
def test_host_can_update_existing_payout_account(host_client, host):
    with mock.patch("payments.paystack.resolve_account_name", return_value="Ngozi Okafor") as resolve, mock.patch(
        "payments.paystack.update_subaccount", return_value="ACCT_existing"
    ) as update, mock.patch("payments.paystack.create_subaccount") as create:
        response = host_client.post(
            "/api/host/payout/",
            {"bank_code": "058", "account_number": "0123456789"},
            format="json",
        )

    assert response.status_code == 200, response.data
    assert response.data["payout_ready"] is True
    assert response.data["payout_account_last4"] == "6789"
    resolve.assert_called_once_with(account_number="0123456789", bank_code="058")
    update.assert_called_once()
    # TuitEase's cut is charged per payment, never via the subaccount default.
    assert update.call_args.kwargs["percentage_charge"] == "0"
    create.assert_not_called()


@pytest.mark.django_db
def test_payout_bank_list_requires_authentication_and_returns_active_banks(host_client):
    with mock.patch(
        "payments.paystack.requests.get",
        return_value=mock.Mock(
            ok=True,
            json=lambda: {
                "status": True,
                "data": [
                    {"name": "Active Bank", "code": "001", "active": True},
                    {"name": "Inactive Bank", "code": "002", "active": False},
                    {"name": "Missing Code", "active": True},
                ],
            },
        ),
    ) as paystack_get:
        response = host_client.get("/api/host/payout/banks/")

    assert response.status_code == 200
    assert response.data == {"banks": [{"name": "Active Bank", "code": "001"}]}
    assert paystack_get.call_args.kwargs["headers"]["Authorization"] == "Bearer sk_test_secret"


@pytest.mark.django_db
def test_payout_bank_list_surfaces_provider_error(host_client):
    with mock.patch("payments.paystack.list_banks", side_effect=PaystackError("Provider unavailable")):
        response = host_client.get("/api/host/payout/banks/")

    assert response.status_code == 503
    assert response.data["detail"] == "Provider unavailable"


@pytest.mark.django_db
def test_free_class_can_publish_without_payout():
    client = APIClient()
    reg = client.post(
        "/api/auth/register/",
        {"name": "Free Host", "email": "f@example.com", "password": "a-strong-pass-77", "accepted_terms": True},
        format="json",
    )
    client.credentials(HTTP_AUTHORIZATION=f"Token {reg.data['token']}")
    resp = client.post("/api/host/classes/", {"title": "Free talk", "price": "0", "capacity": 20, "mode": "online"}, format="json")
    assert resp.status_code == 201


@pytest.mark.django_db
def test_hosts_cannot_see_each_others_classes(host_client, make_class):
    make_class()
    other = APIClient()
    reg = other.post(
        "/api/auth/register/",
        {"name": "Other", "email": "o@example.com", "password": "a-strong-pass-77", "accepted_terms": True},
        format="json",
    )
    other.credentials(HTTP_AUTHORIZATION=f"Token {reg.data['token']}")
    assert other.get("/api/host/classes/").data["count"] == 0
    assert len(host_client.get("/api/host/classes/").data["results"]) == 1


@pytest.mark.django_db
def test_classes_overview_returns_counts_and_next_ten_days(host_client, make_class):
    make_class(title="Soon", days_ahead=3)
    make_class(title="Later", days_ahead=20)
    make_class(title="Draft", days_ahead=4, is_published=False)

    response = host_client.get("/api/host/classes/overview/")

    assert response.status_code == 200
    assert response.data["stats"]["drafts"] == 1
    assert response.data["stats"]["live_classes"] == 2
    assert response.data["stats"]["past_classes"] == 0
    assert response.data["stats"]["students_booked"] == 0
    assert response.data["stats"]["collected_money"] == 0
    assert [row["class_title"] for row in response.data["upcoming_classes"]] == ["Soon"]
    assert response.data["upcoming_classes"][0]["session_total"] == 1
    assert response.data["generated_at"]


@pytest.mark.django_db
def test_host_classes_are_paginated(host_client, make_class):
    for index in range(12):
        make_class(title=f"Class {index}")

    first_page = host_client.get("/api/host/classes/")
    second_page = host_client.get("/api/host/classes/?page=2")

    assert first_page.status_code == 200
    assert first_page.data["count"] == 12
    assert len(first_page.data["results"]) == 10
    assert first_page.data["next"] is not None
    assert second_page.status_code == 200
    assert len(second_page.data["results"]) == 2
    assert second_page.data["previous"] is not None

from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from classes.models import ClassEvent, Session
from hosts.models import Host


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.PAYSTACK_SECRET_KEY = "sk_test_secret"
    settings.WHATSAPP_PROVIDER = "console"
    settings.SMS_PROVIDER = "console"
    settings.GOOGLE_CLIENT_ID = "test-client-id"
    settings.PLATFORM_FEE_PERCENT = "0"


@pytest.fixture
def host(db):
    user = get_user_model().objects.create_user(username="host@example.com", email="host@example.com", password="pw-12345-xyz")
    return Host.objects.create(
        user=user,
        business_name="Ada Codes",
        whatsapp_number="2348011112222",
        paystack_subaccount_code="ACCT_test",
        onboarded_at=timezone.now(),
    )


@pytest.fixture
def host_client(host):
    client = APIClient()
    token, _ = Token.objects.get_or_create(user=host.user)
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


@pytest.fixture
def make_class(host):
    def _make(price="20000", capacity=2, days_ahead=10, **kwargs):
        ce = ClassEvent.objects.create(
            host=host, title=kwargs.pop("title", "Python Bootcamp"), price=Decimal(price), capacity=capacity, **kwargs
        )
        Session.objects.create(class_event=ce, number=1, starts_at=timezone.now() + timedelta(days=days_ahead))
        return ce

    return _make

from decimal import Decimal

import pytest
from rest_framework.test import APIClient


@pytest.mark.django_db
def test_public_pricing_needs_no_auth_and_matches_the_fee_engine(settings):
    settings.PLATFORM_FEE_PERCENT = "4"

    resp = APIClient().get("/api/public/pricing/")

    assert resp.status_code == 200, resp.content
    assert resp.data["currency"] == "NGN"
    assert resp.data["platform_percent"] == "4"
    assert [example["student_pays"] for example in resp.data["examples"]] == [
        "5000.00",
        "20000.00",
        "50000.00",
        "100000.00",
    ]
    for example in resp.data["examples"]:
        assert example["platform_percent"] == "4"
        assert (
            Decimal(example["platform_fee"])
            + Decimal(example["processing_fee"])
            + Decimal(example["host_receives"])
            == Decimal(example["student_pays"])
        )


@pytest.mark.django_db
def test_public_pricing_uses_the_configured_rate(settings):
    settings.PLATFORM_FEE_PERCENT = "3.5"

    resp = APIClient().get("/api/public/pricing/")

    assert resp.status_code == 200
    assert resp.data["platform_percent"] == "3.5"
    first = resp.data["examples"][0]
    assert first["platform_fee"] == "175.00"
    assert first["host_receives"] == "4650.00"

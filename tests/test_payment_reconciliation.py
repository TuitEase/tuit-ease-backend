"""The money path, end to end: which rate applies, who carries Paystack, and what the host keeps."""

from decimal import Decimal
from unittest import mock

import pytest
from rest_framework.test import APIClient

from bookings.models import Booking
from bookings.services import create_booking
from classes.models import ClassEvent
from payments import paystack
from payments.models import Payment
from payments.services import initialize_payment, record_manual_payment

PAY = "payments.services.paystack.initialize_transaction"


@pytest.mark.django_db
def test_publishing_freezes_the_rate_and_later_changes_do_not_reprice(host_client, settings):
    settings.PLATFORM_FEE_PERCENT = "4"
    created = host_client.post(
        "/api/host/classes/",
        {"title": "Live cohort", "price": "50000", "is_published": False, "mode": "online"},
        format="json",
    )
    assert created.status_code == 201, created.content
    class_id = created.data["id"]
    assert created.data["platform_percent"] is None

    published = host_client.patch(f"/api/host/classes/{class_id}/", {"is_published": True}, format="json")
    assert published.status_code == 200, published.content
    assert Decimal(published.data["platform_percent"]) == Decimal("4.00")

    # The platform changes its rate after the class went live. Students who saw
    # the class must keep the original price.
    settings.PLATFORM_FEE_PERCENT = "7"
    edited = host_client.patch(f"/api/host/classes/{class_id}/", {"title": "Live cohort v2"}, format="json")
    assert edited.status_code == 200
    assert Decimal(edited.data["platform_percent"]) == Decimal("4.00")

    preview = host_client.get(f"/api/host/fee-preview/?amount=50000&class_id={class_id}")
    assert preview.status_code == 200
    assert preview.data["platform_percent"] == "4"
    assert preview.data["platform_fee"] == "2000.00"


@pytest.mark.django_db
def test_fee_preview_for_draft_uses_the_current_rate(host, host_client, settings):
    settings.PLATFORM_FEE_PERCENT = "3.5"
    draft = ClassEvent.objects.create(host=host, title="Draft", price=Decimal("50000"), is_published=False)

    preview = host_client.get(f"/api/host/fee-preview/?amount=50000&class_id={draft.pk}")

    assert preview.status_code == 200
    assert preview.data["platform_percent"] == "3.5"
    assert preview.data["platform_fee"] == "1750.00"


@pytest.mark.django_db
def test_payment_ledger_records_the_split_and_sends_exact_charge(make_class, settings):
    settings.PLATFORM_FEE_PERCENT = "4"
    ce = make_class(price="50000")
    booking = create_booking(ce, "Ife Ade", "08031112222")

    with mock.patch(PAY, return_value={"authorization_url": "https://paystack.test/pay"}) as initialize:
        payment, url = initialize_payment(booking)

    assert url == "https://paystack.test/pay"
    kwargs = initialize.call_args.kwargs
    assert kwargs["transaction_charge"] == 200_000  # ₦2,000 TuitEase cut, in kobo
    assert kwargs["subaccount"] == "ACCT_test"

    payment.refresh_from_db()
    assert payment.amount == Decimal("50000.00")
    assert payment.platform_fee == Decimal("2000.00")
    assert payment.processing_fee == Decimal("850.00")  # 1.5% + ₦100
    assert payment.platform_percent == Decimal("4.00")
    assert payment.host_receives == Decimal("47150.00")


@pytest.mark.django_db
def test_manual_payment_carries_no_platform_or_processing_fee(make_class, settings):
    settings.PLATFORM_FEE_PERCENT = "4"
    booking = create_booking(make_class(price="20000"), "Ife Ade", "08031112222")

    payment = record_manual_payment(booking, Decimal("20000"))

    assert payment.method == Payment.Method.MANUAL
    assert payment.platform_fee == Decimal("0")
    assert payment.processing_fee == Decimal("0")
    assert payment.platform_percent is None
    assert payment.host_receives == Decimal("20000.00")


def test_paystack_payload_makes_the_host_bear_the_processing_fee(settings):
    settings.PAYSTACK_SECRET_KEY = "sk_test_secret"
    response = mock.Mock()
    response.json.return_value = {"status": True, "data": {"authorization_url": "https://pay"}}

    with mock.patch("payments.paystack.requests.post", return_value=response) as post:
        paystack.initialize_transaction(
            email="ife@example.com",
            amount=Decimal("50000"),
            reference="ref-1",
            callback_url="https://tuitease.test/return",
            subaccount="ACCT_test",
            transaction_charge=200_000,
        )

    payload = post.call_args.kwargs["json"]
    assert payload["amount"] == 5_000_000
    assert payload["subaccount"] == "ACCT_test"
    assert payload["bearer"] == "subaccount"
    assert payload["transaction_charge"] == 200_000


@pytest.mark.django_db
def test_overview_counts_only_live_classes_for_students_and_money(host_client, make_class):
    live = make_class(title="Live now", days_ahead=5)
    past = make_class(title="Finished", days_ahead=-2)
    make_class(title="Draft", days_ahead=3, is_published=False)

    live_booking = create_booking(live, "Live Student", "08030000001")
    record_manual_payment(live_booking, Decimal("20000"))
    past_booking = create_booking(past, "Past Student", "08030000002")
    record_manual_payment(past_booking, Decimal("20000"))

    response = host_client.get("/api/host/classes/overview/")

    assert response.status_code == 200
    stats = response.data["stats"]
    assert stats["live_classes"] == 1
    assert stats["drafts"] == 1
    assert stats["past_classes"] == 1
    assert stats["students_booked"] == 1
    assert Decimal(str(stats["collected_money"])) == Decimal("20000")


@pytest.mark.django_db
def test_booking_calendar_is_a_real_ics_with_the_group_link(make_class):
    ce = make_class(group_link="https://chat.whatsapp.com/abc123")
    booking = create_booking(ce, "Ife Ade", "08031112222")

    response = APIClient().get(f"/api/public/bookings/{booking.reference}/calendar.ics")

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/calendar")
    body = response.content.decode()
    assert body.startswith("BEGIN:VCALENDAR")
    assert "BEGIN:VEVENT" in body and "END:VCALENDAR" in body
    assert ce.title in body
    assert "Class group: https://chat.whatsapp.com/abc123" in body
    assert f"UID:{booking.reference}-{ce.sessions.first().pk}@tuitease.app" in body


@pytest.mark.django_db
def test_cancelled_booking_has_no_calendar(make_class):
    ce = make_class()
    booking = create_booking(ce, "Ife Ade", "08031112222")
    Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CANCELLED)

    response = APIClient().get(f"/api/public/bookings/{booking.reference}/calendar.ics")

    assert response.status_code == 404

import hashlib
import hmac
import json
from decimal import Decimal
from unittest import mock

import pytest
from rest_framework.test import APIClient

from bookings.models import Booking
from bookings.services import BookingError, cancel_booking, create_booking, expire_unpaid_bookings
from payments.models import Installment, Payment
from reminders.models import Reminder

PAY = "payments.services.paystack.initialize_transaction"


def sign(body: bytes):
    return hmac.new(b"sk_test_secret", body, hashlib.sha512).hexdigest()


def webhook(client, reference, amount_kobo, event="charge.success", signature=None):
    body = json.dumps({"event": event, "data": {"reference": reference, "amount": amount_kobo}}).encode()
    return client.post(
        "/api/webhooks/paystack/", data=body, content_type="application/json",
        HTTP_X_PAYSTACK_SIGNATURE=signature or sign(body),
    )


@pytest.mark.django_db
def test_public_booking_returns_payment_link(make_class):
    ce = make_class()
    client = APIClient()
    with mock.patch(PAY, return_value={"authorization_url": "https://paystack.test/pay"}):
        resp = client.post(
            f"/api/public/classes/{ce.slug}/book/", {"name": "Ife Ade", "phone": "0803 111 2222"}, format="json"
        )
    assert resp.status_code == 201, resp.content
    assert resp.data["authorization_url"] == "https://paystack.test/pay"
    booking = Booking.objects.get()
    assert booking.status == "pending_payment" and booking.student.phone == "2348031112222"


@pytest.mark.django_db
def test_successful_webhook_activates_booking_and_schedules_reminders(make_class):
    ce = make_class()
    booking = create_booking(ce, "Ife Ade", "08031112222")
    with mock.patch(PAY, return_value={"authorization_url": "https://x"}):
        from payments.services import initialize_payment

        payment, _ = initialize_payment(booking)

    client = APIClient()
    resp = webhook(client, payment.reference, 2_000_000)
    assert resp.status_code == 200
    booking.refresh_from_db()
    assert booking.status == "active" and booking.amount_paid == Decimal("20000.00")
    kinds = set(booking.reminders.values_list("kind", flat=True))
    assert {"confirmation", "confirm_seat", "day_before", "hour_before", "thank_you"} <= kinds

    # Replaying the same webhook changes nothing
    assert webhook(client, payment.reference, 2_000_000).status_code == 200
    booking.refresh_from_db()
    assert booking.amount_paid == Decimal("20000.00")
    assert Payment.objects.filter(status="success").count() == 1


@pytest.mark.django_db
def test_webhook_rejects_bad_signature_and_wrong_amount(make_class):
    ce = make_class()
    booking = create_booking(ce, "Ife Ade", "08031112222")
    with mock.patch(PAY, return_value={"authorization_url": "https://x"}):
        from payments.services import initialize_payment

        payment, _ = initialize_payment(booking)
    client = APIClient()
    assert webhook(client, payment.reference, 2_000_000, signature="bad").status_code == 401
    webhook(client, payment.reference, 100)  # wrong amount: acknowledged but not credited
    booking.refresh_from_db()
    assert booking.amount_paid == 0 and booking.status == "pending_payment"


@pytest.mark.django_db
def test_waitlist_and_promotion(make_class, django_capture_on_commit_callbacks):
    ce = make_class(capacity=1)
    first = create_booking(ce, "One", "08030000001")
    with django_capture_on_commit_callbacks(execute=True):
        second = create_booking(ce, "Two", "08030000002")
    assert first.status == "pending_payment" and second.status == "waitlisted"

    with django_capture_on_commit_callbacks(execute=True):
        cancel_booking(first)
    second.refresh_from_db()
    assert second.status == "pending_payment" and second.waitlist_offered_at

    # A promoted student is not expired the instant they are promoted
    assert expire_unpaid_bookings() == []


@pytest.mark.django_db
def test_class_full_without_waitlist_and_duplicate_booking(make_class):
    ce = make_class(capacity=1, waitlist_enabled=False)
    create_booking(ce, "One", "08030000001")
    with pytest.raises(BookingError):
        create_booking(ce, "Two", "08030000002")
    with pytest.raises(BookingError):
        create_booking(ce, "One again", "08030000001")


@pytest.mark.django_db
def test_installments_split_and_manual_payment(make_class):
    ce = make_class(price="30000", allow_installments=True, installment_count=3, installment_interval_days=14)
    booking = create_booking(ce, "Ife", "08031112222", use_installments=True)
    amounts = list(booking.installments.values_list("amount", flat=True))
    assert amounts == [Decimal("10000.00")] * 3

    from payments.services import record_manual_payment

    record_manual_payment(booking, Decimal("10000"))
    booking.refresh_from_db()
    assert booking.status == "active" and booking.payment_state == "part_paid"
    assert booking.installments.filter(status="paid").count() == 1

    with pytest.raises(Exception):
        record_manual_payment(booking, Decimal("99999"))
    record_manual_payment(booking, Decimal("20000"))
    booking.refresh_from_db()
    assert booking.payment_state == "paid" and not booking.installments.filter(status="pending").exists()


@pytest.mark.django_db
def test_installments_not_allowed_when_class_disallows(make_class):
    ce = make_class()
    with pytest.raises(BookingError):
        create_booking(ce, "Ife", "08031112222", use_installments=True)


@pytest.mark.django_db
def test_unpaid_bookings_expire(make_class, django_capture_on_commit_callbacks):
    from datetime import timedelta

    from django.utils import timezone

    ce = make_class()
    booking = create_booking(ce, "Ife", "08031112222")
    Booking.objects.filter(pk=booking.pk).update(created_at=timezone.now() - timedelta(hours=3))
    with django_capture_on_commit_callbacks(execute=True):
        released = expire_unpaid_bookings()
    assert [b.pk for b in released] == [booking.pk]
    booking.refresh_from_db()
    assert booking.status == "cancelled"


@pytest.mark.django_db
def test_host_mark_paid_endpoint(host_client, make_class):
    ce = make_class()
    booking = create_booking(ce, "Ife", "08031112222")
    resp = host_client.post(f"/api/host/bookings/{booking.pk}/mark-paid/", {"amount": "20000"}, format="json")
    assert resp.status_code == 200 and resp.data["payment_state"] == "paid" and resp.data["status"] == "active"
    assert Installment.objects.get(booking=booking).status == "paid"
    assert Reminder.objects.filter(booking=booking).exists()


@pytest.mark.django_db
def test_host_can_remind_paid_student_to_confirm_seat(host_client, make_class):
    from payments.services import record_manual_payment

    booking = create_booking(make_class(days_ahead=2), "Ife", "08031112222")
    record_manual_payment(booking, Decimal("20000"))

    with mock.patch("bookings.views.send_templated", return_value=mock.Mock(ok=True)) as send_message:
        response = host_client.post(f"/api/host/bookings/{booking.pk}/remind/", format="json")

    assert response.status_code == 200
    assert response.data == {"sent": True}
    assert send_message.call_args.args[0] == "confirm_seat"

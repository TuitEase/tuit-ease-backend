from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from bookings.models import Booking
from bookings.services import create_booking
from hosts.models import Host
from payments.models import Installment, Payment
from reminders.models import Reminder


@pytest.mark.django_db
def test_summary_uses_successful_host_payments_and_local_due_installments(host_client, make_class):
    paid_booking = create_booking(make_class(), "Paid Student", "08030000001")
    payment_day = timezone.now() - timedelta(days=1)
    installment = paid_booking.installments.get()
    installment.status = Installment.Status.PAID
    installment.paid_at = payment_day
    installment.save(update_fields=["status", "paid_at"])
    paid_booking.amount_paid = paid_booking.amount_due
    paid_booking.status = Booking.Status.ACTIVE
    paid_booking.save(update_fields=["amount_paid", "status"])
    Payment.objects.create(
        booking=paid_booking,
        amount=Decimal("20000.00"),
        status=Payment.Status.SUCCESS,
        paid_at=timezone.now(),
    )

    overdue_booking = create_booking(
        make_class(price="10000", title="Overdue class"),
        "Late Student",
        "08030000002",
    )
    overdue = overdue_booking.installments.get()
    overdue.due_date = timezone.localdate() - timedelta(days=2)
    overdue.save(update_fields=["due_date"])

    response = host_client.get("/api/host/payments/report/summary/?range=this_month")

    assert response.status_code == 200
    assert response.data["collected_amount"] == Decimal("20000.00")
    assert response.data["successful_payment_count"] == 1
    assert response.data["unique_student_count"] == 1
    assert response.data["paid_on_time_percent"] == 66.7
    assert response.data["still_to_come_amount"] == Decimal("10000.00")
    assert response.data["overdue_amount"] == Decimal("10000.00")
    assert response.data["overdue_booking_count"] == 1


@pytest.mark.django_db
def test_reports_are_scoped_to_the_authenticated_host(host_client, make_class, host):
    other_user = get_user_model().objects.create_user(username="other-host@example.com", password="test-pass")
    other_host = Host.objects.create(
        user=other_user,
        business_name="Other host",
        whatsapp_number="2348099999999",
    )
    other_class = make_class(title="Private class")
    other_class.host = other_host
    other_class.save()
    booking = create_booking(other_class, "Private student", "08030000003")
    Payment.objects.create(
        booking=booking,
        amount=Decimal("20000.00"),
        status=Payment.Status.SUCCESS,
        paid_at=timezone.now(),
    )

    summary = host_client.get("/api/host/payments/report/summary/?range=all")
    ranking = host_client.get("/api/host/payments/report/classes/?range=all")

    assert summary.status_code == 200
    assert summary.data["collected_amount"] == Decimal("0.00")
    assert ranking.status_code == 200
    assert all(row["class_name"] != "Private class" for row in ranking.data["results"])


@pytest.mark.django_db
@override_settings(
    WHATSAPP_PAYMENT_TEMPLATE_APPROVED=False,
    WHATSAPP_PAYMENT_TEMPLATE_NAME="",
)
def test_payment_reminders_are_disabled_without_an_approved_template(host_client, make_class):
    booking = create_booking(make_class(), "Late student", "08030000005")
    installment = booking.installments.get()
    installment.due_date = timezone.localdate() - timedelta(days=1)
    installment.save(update_fields=["due_date"])

    preview = host_client.get("/api/host/payments/report/reminders/preview/")
    send = host_client.post(
        "/api/host/payments/report/reminders/send/",
        {},
        format="json",
    )

    assert preview.status_code == 200
    assert preview.data["send_allowed"] is False
    assert preview.data["eligible_count"] == 1
    assert send.status_code == 503
    assert send.data["error"]["code"] == "template_not_approved"
    assert not Reminder.objects.filter(kind=Reminder.Kind.PAYMENT_DUE).exists()


@pytest.mark.django_db
@override_settings(
    WHATSAPP_PAYMENT_TEMPLATE_APPROVED=True,
    WHATSAPP_PAYMENT_TEMPLATE_NAME="payment_due",
    WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE="en",
)
def test_overdue_reminders_reuse_one_reminder_per_installment_per_day(
    host_client,
    make_class,
    django_capture_on_commit_callbacks,
):
    booking = create_booking(make_class(), "Late student", "08030000006")
    installment = booking.installments.get()
    installment.due_date = timezone.localdate() - timedelta(days=1)
    installment.save(update_fields=["due_date"])

    with patch("payments.views.dispatch_due_reminders.delay") as enqueue:
        with django_capture_on_commit_callbacks(execute=True):
            first = host_client.post(
                "/api/host/payments/report/reminders/send/",
                {},
                format="json",
            )
            replay = host_client.post(
                "/api/host/payments/report/reminders/send/",
                {},
                format="json",
            )
            second_batch = host_client.post(
                "/api/host/payments/report/reminders/send/",
                {},
                format="json",
            )

    assert first.status_code == replay.status_code == second_batch.status_code == 202
    assert first.data == {"queued": 1, "skipped": 0}
    assert replay.data == {"queued": 0, "skipped": 1}
    assert second_batch.data == {"queued": 0, "skipped": 1}
    assert Reminder.objects.filter(
        installment=installment,
        kind=Reminder.Kind.PAYMENT_DUE,
    ).count() == 1
    assert enqueue.call_count == 1


@pytest.mark.django_db
@override_settings(
    WHATSAPP_PAYMENT_TEMPLATE_APPROVED=True,
    WHATSAPP_PAYMENT_TEMPLATE_NAME="payment_due",
    WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE="en",
)
def test_host_can_disable_payment_reminders(host_client, make_class, host):
    host.reminder_overrides = {"payment_due": {"enabled": False}}
    host.save(update_fields=["reminder_overrides"])
    booking = create_booking(make_class(), "Late student", "08030000007")
    installment = booking.installments.get()
    installment.due_date = timezone.localdate() - timedelta(days=1)
    installment.save(update_fields=["due_date"])

    preview = host_client.get("/api/host/payments/report/reminders/preview/")
    send = host_client.post(
        "/api/host/payments/report/reminders/send/",
        {},
        format="json",
    )

    assert preview.status_code == 200
    assert preview.data["send_allowed"] is False
    assert preview.data["eligible_count"] == 0
    assert preview.data["disabled_reason"] == "Payment reminders are disabled in your settings."
    assert send.status_code == 409
    assert not Reminder.objects.filter(
        installment=installment,
        kind=Reminder.Kind.PAYMENT_DUE,
    ).exists()


@pytest.mark.django_db
@override_settings(
    WHATSAPP_PAYMENT_TEMPLATE_APPROVED=True,
    WHATSAPP_PAYMENT_TEMPLATE_NAME="payment_due",
    WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE="en",
    WHATSAPP_PROVIDER="console",
)
def test_queued_overdue_reminder_sends_once_and_records_success(make_class):
    from reminders.services import send_reminder

    booking = create_booking(make_class(), "Late student", "08030000008")
    installment = booking.installments.get()
    installment.due_date = timezone.localdate() - timedelta(days=1)
    installment.save(update_fields=["due_date"])
    reminder = Reminder.objects.create(
        booking=booking,
        installment=installment,
        kind=Reminder.Kind.PAYMENT_DUE,
        scheduled_for=timezone.now(),
    )

    assert send_reminder(reminder.pk) == Reminder.Status.SENT
    assert send_reminder(reminder.pk) is None

    reminder.refresh_from_db()
    installment.refresh_from_db()
    assert reminder.status == Reminder.Status.SENT
    assert reminder.sent_at is not None
    assert installment.reminders_sent == 1
    assert installment.last_reminded_on == timezone.localdate()


@pytest.mark.django_db
@override_settings(
    WHATSAPP_PAYMENT_TEMPLATE_APPROVED=True,
    WHATSAPP_PAYMENT_TEMPLATE_NAME="payment_due",
    WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE="en_GB",
    WHATSAPP_PROVIDER="cloud",
    WHATSAPP_API_TOKEN="test-token",
    WHATSAPP_PHONE_NUMBER_ID="phone-id",
)
def test_payment_nudge_uses_approved_whatsapp_template(make_class):
    from reminders.services import send_templated

    booking = create_booking(make_class(), "Ife Ade", "08030000009")
    with patch("reminders.messaging.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        result = send_templated(
            "payment_due",
            booking,
            extra={"installment_amount": "₦20,000", "due_phrase": "2 days ago (overdue)"},
        )

    assert result.ok is True
    payload = post.call_args.kwargs["json"]
    assert payload["type"] == "template"
    assert payload["template"]["name"] == "payment_due"
    assert payload["template"]["language"] == {"code": "en_GB"}
    assert [item["text"] for item in payload["template"]["components"][0]["parameters"]] == [
        "Ife",
        "₦20,000",
        "Python Bootcamp",
        "2 days ago (overdue)",
        f"http://localhost:3000/pay/{booking.reference}/",
    ]

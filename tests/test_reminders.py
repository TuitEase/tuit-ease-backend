from datetime import timedelta
from decimal import Decimal

import pytest
from django.test import override_settings
from django.utils import timezone

from bookings.models import Booking
from bookings.services import create_booking, release_unconfirmed_seats
from payments.services import record_manual_payment
from payments.tasks import send_installment_reminders
from reminders.messaging import send_message
from reminders.models import MessageLog, Reminder
from reminders.services import handle_inbound_message
from reminders.summary import build_host_summary, dashboard_stats
from reminders.tasks import dispatch_due_reminders, send_host_daily_summaries


def paid_booking(ce, name="Ife Ade", phone="08031112222"):
    booking = create_booking(ce, name, phone)
    record_manual_payment(booking, ce.price)
    booking.refresh_from_db()
    return booking


@pytest.mark.django_db
def test_confirmation_is_sent_by_dispatcher(make_class):
    booking = paid_booking(make_class())
    result = dispatch_due_reminders()
    assert result["sent"] == 1  # only the confirmation is due right now
    reminder = booking.reminders.get(kind="confirmation")
    assert reminder.status == "sent" and reminder.channel == "whatsapp"
    body = MessageLog.objects.filter(direction="out").first().body
    assert "Ife" in body and "Python Bootcamp" in body


@pytest.mark.django_db
def test_due_reminders_sent_once_only(make_class):
    booking = paid_booking(make_class(days_ahead=2))  # the 3-days-before nudge is already in the past
    kinds = set(booking.reminders.values_list("kind", flat=True))
    assert "confirm_seat" not in kinds  # moments already past are skipped, never sent late
    assert {"day_before", "hour_before"} <= kinds
    booking.reminders.filter(kind="hour_before").update(scheduled_for=timezone.now() - timedelta(minutes=1))
    dispatch_due_reminders()
    dispatch_due_reminders()
    assert MessageLog.objects.filter(body__contains="starts in about an hour").count() == 1


@pytest.mark.django_db
def test_reply_yes_confirms_seat_and_cancels_confirm_nudge(make_class):
    booking = paid_booking(make_class())
    Reminder.objects.filter(booking=booking, kind="confirm_seat").update(scheduled_for=timezone.now() - timedelta(minutes=1))
    assert handle_inbound_message("2348031112222", "YES") == "confirmed 1"
    booking.refresh_from_db()
    assert booking.confirmed_at is not None
    dispatch_due_reminders()
    assert booking.reminders.get(kind="confirm_seat").status == "skipped"


@pytest.mark.django_db
def test_stop_opts_out_and_blocks_messages(make_class):
    booking = paid_booking(make_class())
    assert handle_inbound_message("2348031112222", "STOP") == "opted out"
    result = send_message(booking.student.phone, "hello", student=booking.student)
    assert result.skipped and not result.ok
    dispatch_due_reminders()
    assert booking.reminders.get(kind="confirmation").status == "skipped"


@pytest.mark.django_db
def test_unknown_sender_is_logged_not_crashing():
    assert handle_inbound_message("2349990000000", "hello") == "unknown sender"


@pytest.mark.django_db
def test_host_can_disable_a_reminder_kind(make_class, host):
    host.reminder_overrides = {"confirmation": {"enabled": False}}
    host.save()
    booking = paid_booking(make_class())
    dispatch_due_reminders()
    assert booking.reminders.get(kind="confirmation").status == "skipped"


@pytest.mark.django_db
def test_unconfirmed_unpaid_seats_are_released_but_paid_seats_kept(make_class, django_capture_on_commit_callbacks):
    ce = make_class(price="30000", allow_installments=True, installment_count=2, capacity=2, days_ahead=1)
    part = create_booking(ce, "Part Payer", "08030000001", use_installments=True)
    record_manual_payment(part, Decimal("15000"))
    full = create_booking(ce, "Full Payer", "08030000002")
    record_manual_payment(full, Decimal("30000"))

    with django_capture_on_commit_callbacks(execute=True):
        released = release_unconfirmed_seats()
    assert [b.pk for b in released] == [part.pk]
    full.refresh_from_db()
    assert full.status == Booking.Status.ACTIVE


@pytest.mark.django_db
def test_installment_reminders_escalate_once_per_day(make_class):
    ce = make_class(price="20000", allow_installments=True, installment_count=2, installment_interval_days=14)
    booking = create_booking(ce, "Ife", "08031112222", use_installments=True)
    record_manual_payment(booking, Decimal("10000"))
    second = booking.installments.get(number=2)
    second.due_date = timezone.localdate()  # due today
    second.save()
    with override_settings(
        WHATSAPP_PAYMENT_TEMPLATE_APPROVED=False,
        WHATSAPP_PAYMENT_TEMPLATE_NAME="",
    ):
        assert send_installment_reminders() == 0  # no unapproved free-form payment messages
    with override_settings(
        WHATSAPP_PAYMENT_TEMPLATE_APPROVED=True,
        WHATSAPP_PAYMENT_TEMPLATE_NAME="payment_due",
        WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE="en",
    ):
        assert send_installment_reminders() == 1
        assert send_installment_reminders() == 0  # not twice on the same day
        dispatch_due_reminders()
    assert MessageLog.objects.filter(body__contains="is due today").exists()


@pytest.mark.django_db
def test_daily_summary_sent_once_at_chosen_hour(make_class, host):
    from reminders.summary import host_local_now

    paid_booking(make_class(days_ahead=2))
    host.summary_hour = host_local_now(host).hour
    host.save()
    assert send_host_daily_summaries() == 1
    assert send_host_daily_summaries() == 0
    msg = MessageLog.objects.filter(phone=host.whatsapp_number).first().body
    assert "Python Bootcamp" not in msg and "outstanding" in msg.lower()


@pytest.mark.django_db
def test_summary_flags_at_risk_students_and_missing_payout(make_class, host):
    host.paystack_subaccount_code = ""
    host.save()
    paid_booking(make_class(days_ahead=2))
    text = build_host_summary(host)
    assert "may not show up" in text and "has not confirmed" in text
    assert "payout" in text.lower()


@pytest.mark.django_db
def test_dashboard_counts_students_with_outstanding_balances(make_class):
    booking = create_booking(make_class(), "Outstanding Student", "08031112222")
    record_manual_payment(booking, Decimal("5000"))

    stats = dashboard_stats(booking.class_event.host)

    assert stats["active_students"] == 1
    assert stats["outstanding_students"] == 1

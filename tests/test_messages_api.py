import pytest
from django.utils import timezone

from bookings.services import create_booking
from payments.services import record_manual_payment
from reminders.models import Reminder


def create_paid_booking(class_event):
    booking = create_booking(class_event, "Ife Adebayo", "08031112222")
    record_manual_payment(booking, class_event.price)
    booking.refresh_from_db()
    return booking


@pytest.mark.django_db
def test_messages_summary_and_issues_are_host_scoped(host_client, make_class, settings):
    settings.MESSAGE_CAP_PER_DAY = 10
    ce = make_class()
    booking = create_paid_booking(ce)
    now = timezone.now()
    failed = booking.reminders.get(kind="confirmation")
    failed.status = Reminder.Status.FAILED
    failed.error = "provider detail"
    failed.save(update_fields=["status", "error"])
    fallback = booking.reminders.get(kind="day_before")
    fallback.status = Reminder.Status.SENT
    fallback.channel = "sms"
    fallback.sent_at = now
    fallback.save(update_fields=["status", "channel", "sent_at"])

    summary = host_client.get("/api/host/messages/summary/").data
    assert summary["needs_attention"] == 2
    assert summary["sent_today"] == 1
    assert summary["daily_limit"] == 10
    assert summary["messages_remaining"] == 9

    issues = host_client.get("/api/host/messages/issues/").data["results"]
    assert {row["state"] for row in issues} == {"failed", "sms_fallback"}
    assert all("provider detail" not in row["reason_text"] for row in issues)

    filtered = host_client.get(f"/api/host/messages/issues/?class={ce.pk}").data["results"]
    assert len(filtered) == 2
    assert host_client.get("/api/host/messages/issues/?class=999999").status_code == 404


@pytest.mark.django_db
def test_retry_and_handled_keep_the_real_delivery_status(host_client, make_class):
    booking = create_paid_booking(make_class())
    reminder = booking.reminders.get(kind="confirmation")
    reminder.status = Reminder.Status.FAILED
    reminder.save(update_fields=["status"])

    response = host_client.post(f"/api/host/messages/{reminder.pk}/retry/")
    assert response.status_code == 200
    reminder.refresh_from_db()
    assert reminder.status == Reminder.Status.PENDING

    reminder.status = Reminder.Status.FAILED
    reminder.save(update_fields=["status"])
    response = host_client.post(f"/api/host/messages/{reminder.pk}/handled/")
    assert response.status_code == 200
    reminder.refresh_from_db()
    assert reminder.status == Reminder.Status.FAILED
    assert reminder.handled_at is not None
    assert host_client.post(f"/api/host/messages/{reminder.pk}/handled/").status_code == 404


@pytest.mark.django_db
def test_activity_and_preview_return_current_reminder_templates(host_client, make_class):
    ce = make_class()
    booking = create_paid_booking(ce)
    reminder = booking.reminders.get(kind="confirmation")
    reminder.status = Reminder.Status.SENT
    reminder.channel = "whatsapp"
    reminder.sent_at = timezone.now()
    reminder.save(update_fields=["status", "channel", "sent_at"])

    activity = host_client.get("/api/host/messages/activity/").data["results"]
    row = next(item for item in activity if item["id"] == reminder.pk)
    assert row["kind_label"] == "Booking confirmation"
    assert row["delivery_status"] == "sent"

    preview = host_client.get(f"/api/host/messages/previews/?class={ce.pk}").data
    assert preview["sample_student"] == "Ife Adebayo"
    assert "Python Bootcamp" in preview["confirmation"]["rendered_text"]

    draft = host_client.get(
        f"/api/host/classes/{ce.pk}/announcement/preview/?text=Bring%20a%20towel&student_id={booking.student_id}"
    ).data
    assert draft["in_template"] is False
    assert draft["template_approved"] is False
    assert "Bring a towel" in draft["rendered_text"]


@pytest.mark.django_db
def test_announcement_sending_is_blocked_until_a_template_is_approved(host_client, make_class):
    ce = make_class()
    response = host_client.post(
        f"/api/host/classes/{ce.pk}/reminders/send/",
        {"message": "Bring a towel"},
        format="json",
    )
    assert response.status_code == 409
    assert response.data["error"]["code"] == "template_not_approved"
    assert not ce.bookings.exists()

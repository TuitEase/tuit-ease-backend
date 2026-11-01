from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bookings.models import Booking, Student

from . import templates
from .messaging import send_message
from .models import MessageLog, Reminder


def booking_context(booking, session=None):
    """Template variables for a booking (optionally about one session)."""
    ce = booking.class_event
    host = ce.host
    session = session or ce.next_session or ce.first_session
    ctx = {
        "student_name": booking.student.name.split()[0] if booking.student.name else "there",
        "class_title": ce.title,
        "host_name": host.business_name,
        "where": templates.where_text(ce, session),
        "amount_paid": templates.money(booking.amount_paid, ce.currency),
        "amount_due": templates.money(booking.amount_due, ce.currency),
        "booking_ref": str(booking.reference)[:8].upper(),
        "pay_link": f"{settings.FRONTEND_URL}/pay/{booking.reference}",
        "class_link": f"{settings.FRONTEND_URL}/c/{ce.slug}",
        "followup": "",
    }
    if session:
        local = templates.local_dt(session.starts_at, host)
        ctx["date"] = local.strftime("%A, %d %B")
        ctx["time"] = local.strftime("%I:%M %p").lstrip("0")
        if session.replay_link:
            ctx["followup"] = f"Replay: {session.replay_link}"
    return ctx


def schedule_reminders(booking):
    """Create the reminder sequence for a booking that now holds a confirmed seat.

    Safe to call more than once: existing reminders are left alone.
    """
    now = timezone.now()
    ce = booking.class_event
    sessions = list(ce.sessions.order_by("starts_at"))
    wanted = [(Reminder.Kind.CONFIRMATION, None, now)]


    for index, session in enumerate(sessions):
        if ce.price <= Decimal('0'):
            break # only paid classes activate reminders
        if session.ends_at <= now:
            continue
        if index == 0 and ce.require_seat_confirmation:
            wanted.append((Reminder.Kind.CONFIRM_SEAT, session, session.starts_at - timedelta(days=3)))
        wanted.append((Reminder.Kind.DAY_BEFORE, session, session.starts_at - timedelta(days=1)))
        wanted.append((Reminder.Kind.HOUR_BEFORE, session, session.starts_at - timedelta(hours=1)))
        wanted.append((Reminder.Kind.THANK_YOU, session, session.ends_at + timedelta(hours=1)))

    created = []
    for kind, session, when in wanted:
        if kind != Reminder.Kind.CONFIRMATION and when <= now:
            continue  # moments already past are skipped, not sent late
        reminder, was_created = Reminder.objects.get_or_create(
            booking=booking, session=session, kind=kind, defaults={"scheduled_for": when}
        )
        if was_created:
            created.append(reminder)
    return created


def send_reminder(reminder_id):
    """Claim and send one reminder. Returns the final status, or None if it was not ours to send."""
    with transaction.atomic():
        claimed = Reminder.objects.filter(pk=reminder_id, status=Reminder.Status.PENDING).update(
            status=Reminder.Status.SENDING
        )
    if not claimed:
        return None

    reminder = Reminder.objects.select_related("booking__student", "booking__class_event__host", "session").get(
        pk=reminder_id
    )
    booking = reminder.booking

    skip_reason = None
    if booking and booking.status != Booking.Status.ACTIVE:
        skip_reason = "booking not active"
    elif reminder.kind == Reminder.Kind.CONFIRM_SEAT and booking.confirmed_at:
        skip_reason = "already confirmed"
    body = None
    if not skip_reason:
        if reminder.message_body:
            body = templates.render(
                reminder.kind, booking.class_event.host, 
                {
                    "student_name": booking.student.name, 'class_title': booking.class_event.title,
                    "followup": reminder.message_body, "host_name": booking.class_event.host.business_name
                }
            )
        else:
            body = templates.render(reminder.kind, booking.class_event.host, booking_context(booking, reminder.session))
        if body is None:
            skip_reason = "disabled by host"

    if skip_reason:
        Reminder.objects.filter(pk=reminder.pk).update(status=Reminder.Status.SKIPPED, error=skip_reason)
        return Reminder.Status.SKIPPED

    result = send_message(booking.student.phone, body, student=booking.student)
    if result.skipped:
        Reminder.objects.filter(pk=reminder.pk).update(status=Reminder.Status.SKIPPED, error=result.error)
        return Reminder.Status.SKIPPED
    if result.ok:
        Reminder.objects.filter(pk=reminder.pk).update(
            status=Reminder.Status.SENT, sent_at=timezone.now(), channel=result.channel, error=""
        )
        return Reminder.Status.SENT
    Reminder.objects.filter(pk=reminder.pk).update(status=Reminder.Status.FAILED, error=result.error)
    return Reminder.Status.FAILED


def send_templated(kind, booking, session=None, extra=None):
    """Send a one-off message (waitlist offers, payment nudges...) outside the reminder schedule."""
    ctx = booking_context(booking, session)
    ctx.update(extra or {})
    body = templates.render(kind, booking.class_event.host, ctx)
    if body is None:
        return None
    return send_message(booking.student.phone, body, student=booking.student)


def handle_inbound_message(phone: str, text: str):
    """Process a student's reply. Returns a short description of what happened (for logs/tests)."""
    from .messaging import send_message as _send

    digits = "".join(ch for ch in phone if ch.isdigit())
    students = list(Student.objects.filter(phone=digits))
    for student in students:
        MessageLog.objects.create(direction="in", channel="whatsapp", phone=digits, student=student, body=text)
    if not students:
        MessageLog.objects.create(direction="in", channel="whatsapp", phone=digits, body=text)
        return "unknown sender"

    word = (text or "").strip().lower().strip(".! ")
    if word in {"yes", "y", "yes."}:
        now = timezone.now()
        bookings = Booking.objects.filter(
            student__in=students, status=Booking.Status.ACTIVE, confirmed_at__isnull=True
        )
        count = bookings.update(confirmed_at=now)
        if count:
            _send(digits, "Thank you, your seat is confirmed. See you there!", student=students[0])
        return f"confirmed {count}"
    if word in {"stop", "unsubscribe", "cancel reminders"}:
        Student.objects.filter(pk__in=[s.pk for s in students]).update(whatsapp_opt_out=True)
        _send(digits, "You won't receive more reminders from us. Reply START to turn them back on.", respect_opt_out=False)
        return "opted out"
    if word == "start":
        Student.objects.filter(pk__in=[s.pk for s in students]).update(whatsapp_opt_out=False)
        return "opted in"
    return "ignored"

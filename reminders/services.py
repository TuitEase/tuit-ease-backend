from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from bookings.models import Booking, Student

from . import templates
from .messaging import send_approved_template, send_message
from .models import MessageLog, Reminder


def booking_context(booking, session=None, message_body=None):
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
        "pay_link": f"{settings.FRONTEND_URL.rstrip('/')}/pay/{booking.reference}/",
        "class_link": f"{settings.FRONTEND_URL}/c/{ce.slug}",
        "followup": message_body.strip() if message_body else "",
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


def queue_payment_due_reminder(installment, scheduled_for=None):
    """Queue one payment reminder using the existing Reminder lifecycle."""
    booking = installment.booking
    host = booking.class_event.host
    local_now = timezone.now() if scheduled_for is None else scheduled_for
    today = local_now.astimezone(ZoneInfo(host.timezone or settings.TIME_ZONE)).date()
    if installment.last_reminded_on == today:
        return False

    reminder, created = Reminder.objects.get_or_create(
        installment=installment,
        kind=Reminder.Kind.PAYMENT_DUE,
        defaults={
            "booking": booking,
            "scheduled_for": local_now,
            "status": Reminder.Status.PENDING,
        },
    )
    if not created:
        if reminder.status in (Reminder.Status.PENDING, Reminder.Status.SENDING):
            return False
        previous_date = reminder.scheduled_for.astimezone(
            ZoneInfo(host.timezone or settings.TIME_ZONE)
        ).date()
        if previous_date == today:
            return False
        Reminder.objects.filter(pk=reminder.pk).update(
            booking=booking,
            session=None,
            scheduled_for=local_now,
            status=Reminder.Status.PENDING,
            channel="",
            sent_at=None,
            handled_at=None,
            error="",
            message_body=None,
        )
    return True


def send_reminder(reminder_id):
    """Claim and send one reminder. Returns the final status, or None if it was not ours to send."""
    with transaction.atomic():
        claimed = Reminder.objects.filter(pk=reminder_id, status=Reminder.Status.PENDING).update(
            status=Reminder.Status.SENDING
        )
    if not claimed:
        return None

    reminder = Reminder.objects.select_related(
        "booking__student",
        "booking__class_event__host",
        "session",
        "installment",
    ).get(pk=reminder_id)
    booking = reminder.booking

    skip_reason = None
    allowed_statuses = [Booking.Status.ACTIVE]
    if reminder.kind == Reminder.Kind.PAYMENT_DUE:
        allowed_statuses.append(Booking.Status.PENDING_PAYMENT)
    if booking and booking.status not in allowed_statuses:
        skip_reason = "booking not active"
    elif reminder.kind == Reminder.Kind.CONFIRM_SEAT and booking.confirmed_at:
        skip_reason = "already confirmed"
    elif reminder.kind == Reminder.Kind.PAYMENT_DUE and (
        reminder.installment is None
        or reminder.installment.status != reminder.installment.Status.PENDING
    ):
        skip_reason = "instalment is no longer pending"

    if reminder.kind == Reminder.Kind.PAYMENT_DUE and skip_reason is None:
        installment = reminder.installment
        host = booking.class_event.host
        today = timezone.now().astimezone(ZoneInfo(host.timezone or settings.TIME_ZONE)).date()
        offset = (today - installment.due_date).days
        due_phrase = (
            "tomorrow" if offset < 0 else
            "today" if offset == 0 else
            f"{offset} day{'s' if offset != 1 else ''} ago (overdue)"
        )
        earlier_unpaid = installment.booking.installments.filter(
            status=installment.Status.PENDING
        ).filter(
            Q(due_date__lt=installment.due_date)
            | Q(due_date=installment.due_date, number__lt=installment.number)
            | Q(due_date=installment.due_date, number=installment.number, pk__lt=installment.pk)
        ).aggregate(amount=Sum("amount"))["amount"] or Decimal("0")
        amount = min(installment.amount, max(booking.balance - earlier_unpaid, Decimal("0")))
        if amount <= 0:
            skip_reason = "no remaining balance"
        else:
            result = send_templated(
                "payment_due",
                booking,
                extra={
                    "installment_amount": templates.money(amount, booking.class_event.currency),
                    "due_phrase": due_phrase,
                },
            )
            if result is None:
                Reminder.objects.filter(pk=reminder.pk).update(
                    status=Reminder.Status.SKIPPED,
                    error="disabled by host",
                )
                return Reminder.Status.SKIPPED
            if result.skipped:
                Reminder.objects.filter(pk=reminder.pk).update(
                    status=Reminder.Status.SKIPPED,
                    error=result.error,
                )
                return Reminder.Status.SKIPPED
            if not result.ok:
                Reminder.objects.filter(pk=reminder.pk).update(
                    status=Reminder.Status.FAILED,
                    error=result.error,
                )
                return Reminder.Status.FAILED
            installment.reminders_sent += 1
            installment.last_reminded_on = today
            installment.save(update_fields=["reminders_sent", "last_reminded_on"])
            Reminder.objects.filter(pk=reminder.pk).update(
                status=Reminder.Status.SENT,
                sent_at=timezone.now(),
                channel=result.channel,
                error="",
            )
            return Reminder.Status.SENT

    body = None
    if not skip_reason:
        if reminder.message_body:
            body = templates.render(reminder.kind, booking.class_event.host, booking_context(booking, message_body=reminder.message_body))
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
    if kind == "payment_due":
        template_name = settings.WHATSAPP_PAYMENT_TEMPLATE_NAME
        return send_approved_template(
            booking.student.phone,
            template_name,
            settings.WHATSAPP_PAYMENT_TEMPLATE_LANGUAGE,
            [
                ctx.get("student_name", ""),
                ctx.get("installment_amount", templates.money(booking.balance, booking.class_event.currency)),
                ctx.get("class_title", ""),
                ctx.get("due_phrase", "now"),
                ctx.get("pay_link", ""),
            ],
            body,
            student=booking.student,
        )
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

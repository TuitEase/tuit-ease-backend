"""The host's daily 'copilot' summary and the numbers behind the dashboard."""

from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import F, Sum, Count, Q
from django.utils import timezone

from bookings.models import Booking
from classes.models import ClassEvent
from payments.models import Payment
from reminders.templates import money
from reminders.models import Reminder



def build_reminder_stats(bookings, now=None):
    """Aggregate reminder stats for a set of bookings."""
    stats = bookings.aggregate(
        needs_attention=Count(
            "reminders", 
            filter=Q(
                reminders__channel="whatsapp", 
                reminders__status=Reminder.Status.SENT
            )
        ),
        sent_today=Count(
            "reminders",
            filter=Q(
                reminders__sent_at__gte=timezone.now().replace(hour=0, minute=0, second=0, microsecond=0),
                reminders__status=Reminder.Status.SENT
            )
        ),
        scheduled_next_24h=Count(
            "reminders",
            filter=Q(
                reminders__scheduled_for__gte=timezone.now(),
                reminders__scheduled_for__lte=timezone.now() + timezone.timedelta(hours=24),
                reminders__status=Reminder.Status.PENDING
            )
        ),
        total_delivered_last_30=Count(
            "reminders",
            filter=Q(
                reminders__sent_at__gte=timezone.now() - timezone.timedelta(days=30),
                reminders__status=Reminder.Status.SENT
            )
        ),
        total_in_last_30=Count(
            "reminders",
            filter=Q(
                reminders__created_at__gte=timezone.now() - timezone.timedelta(days=30),
                reminders__status__in=[Reminder.Status.SENT, Reminder.Status.FAILED, Reminder.Status.SKIPPED]
            )
        )
    )

    percentage = (stats["total_delivered_last_30"] / stats["total_in_last_30"] * 100) if stats["total_in_last_30"] > 0 else 0
    stats["delivery_rate_last_30"] = round(percentage, 2)

    return stats

def build_student_message_summary(student):
    booking_ids = student.bookings.values_list('id', flat=True)
    reminders = (
        Reminder.objects.filter(status=Reminder.Status.SENT, booking__in=booking_ids)
    )
    return reminders

def build_student_booking_summary(student):
    bookings = (
        student.bookings.prefetch_related("installments")
    )
    return bookings

def build_payment_summary(student):
    booking_ids = student.bookings.values_list("pk")
    payments = Payment.objects.filter(booking__in=booking_ids).select_related('booking')
    return payments

def build_student_summary(student):
    bookings = student.bookings.select_related("class_event")
    attendance = bookings.aggregate(
        sessions_attended=Count(
            'attendance', distinct=True,
            filter=Q(attendance__present=True)
        ),
        sessions_not_attended=Count(
            "attendance", distinct=True,
            filter=Q(attendance__present=False)
        ),
        total_paid=Sum(
            "amount_paid",
        )
    )
    sessions_attended = attendance['sessions_attended']
    sessions_not_attended = attendance['sessions_not_attended']
    total_session = max(sessions_attended + sessions_not_attended, 0)

    #fix zero division issue
    if total_session > 0:
        rate = (sessions_attended / total_session) * 100
    else:
        rate = 0


    total_paid = attendance['total_paid']
    expected = bookings.exclude(status__in=[Booking.Status.WAITLISTED, Booking.Status.CANCELLED]).aggregate(total=Sum("amount_due"))["total"] or Decimal("0")
    return {
        "id": str(student.pk),
        "first_seen_at": str(student.created_at),
        "name": getattr(student, "name", None),
        "phone": getattr(student, "phone", None),
        "email": getattr(student, "email", None),
        "whatsapp_reachable": student.whatsapp_opt_out == False,
        "stats": {
            "classes_booked": bookings.filter(status__in=Booking.SEAT_HOLDING_STATUSES).count(),
            "sessions_attended": sessions_attended,
            "missed_session": sessions_not_attended,
            "attendance_rate": min(rate, 100),
            "total_paid": total_paid,
            "outstanding": max(expected - total_paid, Decimal("0"))
        }
    }


def at_risk_bookings(host, now=None, within_days=3):
    """Active students for classes starting soon who have not confirmed or have an unpaid balance."""
    now = now or timezone.now()
    soon = now + timedelta(days=within_days)
    upcoming_ids = (
        ClassEvent.objects.filter(host=host, sessions__starts_at__gte=now, sessions__starts_at__lte=soon)
        .values_list("id", flat=True)
        .distinct()
    )
    qs = Booking.objects.filter(class_event_id__in=upcoming_ids, status=Booking.Status.ACTIVE).select_related(
        "student", "class_event"
    )
    risky = []
    for booking in qs:
        reasons = []
        if booking.class_event.require_seat_confirmation and not booking.confirmed_at:
            reasons.append("has not confirmed")
        if booking.balance > 0:
            reasons.append(f"owes {money(booking.balance, booking.class_event.currency)}")
        if reasons:
            risky.append((booking, reasons))
    return risky


def dashboard_stats(host, now=None):
    now = now or timezone.now()
    bookings = Booking.objects.filter(class_event__host=host).exclude(status=Booking.Status.CANCELLED)
    active = bookings.filter(status=Booking.Status.ACTIVE)
    collected = Payment.objects.filter(booking__class_event__host=host, status=Payment.Status.SUCCESS).aggregate(
        total=Sum("amount")
    )["total"] or Decimal("0")
    expected = bookings.exclude(status=Booking.Status.WAITLISTED).aggregate(total=Sum("amount_due"))["total"] or Decimal("0")
    return {
        "classes": host.classes.count(),
        "active_students": active.count(),
        "outstanding_students": active.filter(amount_paid__lt=F("amount_due")).count(),
        "waitlisted": bookings.filter(status=Booking.Status.WAITLISTED).count(),
        "collected": collected,
        "expected": expected,
        "outstanding": max(expected - collected, Decimal("0")),
        "at_risk": len(at_risk_bookings(host, now)),
        "payout_ready": host.payout_ready,
    }


def build_host_summary(host, now=None):
    now = now or timezone.now()
    since = now - timedelta(hours=24)
    received = Payment.objects.filter(
        booking__class_event__host=host, status=Payment.Status.SUCCESS, paid_at__gte=since
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    stats = dashboard_stats(host, now)
    upcoming = (
        ClassEvent.objects.filter(host=host, sessions__starts_at__gte=now, sessions__starts_at__lte=now + timedelta(days=3))
        .distinct()
        .count()
    )
    lines = [
        f"Good morning! Here's your summary for {host.business_name}:",
        f"- Payments received in the last 24 hours: {money(received)}",
        f"- Still outstanding: {money(stats['outstanding'])}",
        f"- Classes in the next 3 days: {upcoming}",
    ]
    risky = at_risk_bookings(host, now)
    if risky:
        lines.append(f"- {len(risky)} student(s) may not show up:")
        for booking, reasons in risky[:5]:
            lines.append(f"   {booking.student.name}: {', '.join(reasons)}")
        if len(risky) > 5:
            lines.append(f"   ...and {len(risky) - 5} more")
    if not host.payout_ready:
        lines.append("Reminder: add your payout account in settings so you can publish paid classes.")
    return "\n".join(lines)


def host_local_now(host, now=None):
    return (now or timezone.now()).astimezone(ZoneInfo(host.timezone or "Africa/Lagos"))

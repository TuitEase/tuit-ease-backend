from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from bookings.models import Booking
from reminders.services import send_templated

from .models import Installment

# Days relative to the due date on which we nudge: the day before, the day itself, then escalating.
NUDGE_OFFSETS = [-1, 0, 1, 3, 7]


def phrase_for(offset_days: int) -> str:
    if offset_days < 0:
        return "tomorrow"
    if offset_days == 0:
        return "today"
    return f"{offset_days} day{'s' if offset_days != 1 else ''} ago (overdue)"


@shared_task
def send_installment_reminders():
    """Politely chase instalments that are due or overdue, at most once per day each."""
    today = timezone.localdate()
    sent = 0
    pending = Installment.objects.filter(
        status=Installment.Status.PENDING,
        booking__status__in=[Booking.Status.ACTIVE, Booking.Status.PENDING_PAYMENT],
        due_date__lte=today + timedelta(days=1),
        due_date__gte=today - timedelta(days=7),
    ).select_related("booking__student", "booking__class_event__host")
    for inst in pending:
        if inst.last_reminded_on == today:
            continue
        offset = (today - inst.due_date).days
        if offset not in NUDGE_OFFSETS:
            continue
        send_templated(
            "payment_due",
            inst.booking,
            extra={
                "installment_amount": f"₦{inst.amount:,.0f}",
                "due_phrase": phrase_for(offset),
            },
        )
        inst.reminders_sent += 1
        inst.last_reminded_on = today
        inst.save(update_fields=["reminders_sent", "last_reminded_on"])
        sent += 1
    return sent

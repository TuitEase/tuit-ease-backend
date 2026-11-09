from datetime import timedelta
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from bookings.models import Booking
from reminders import templates
from reminders.messaging import payment_template_is_configured
from reminders.services import queue_payment_due_reminder

from .models import Installment

NUDGE_OFFSETS = [-1, 0, 1, 3, 7]
logger = logging.getLogger(__name__)


def phrase_for(offset_days: int) -> str:
    if offset_days < 0:
        return "tomorrow"
    if offset_days == 0:
        return "today"
    return f"{offset_days} day{'s' if offset_days != 1 else ''} ago (overdue)"


@shared_task
def send_installment_reminders():
    """Queue due-payment reminders through the shared Reminder dispatcher."""
    if not payment_template_is_configured():
        return 0

    today = timezone.localdate()
    queued = 0
    pending = Installment.objects.filter(
        status=Installment.Status.PENDING,
        booking__status__in=[Booking.Status.ACTIVE, Booking.Status.PENDING_PAYMENT],
        due_date__lte=today + timedelta(days=3),
        due_date__gte=today - timedelta(days=9),
    ).select_related(
        "booking__student",
        "booking__class_event__host",
    )
    for installment in pending:
        host = installment.booking.class_event.host
        if not templates.is_enabled("payment_due", host):
            continue
        try:
            local_today = timezone.now().astimezone(
                ZoneInfo(host.timezone or settings.TIME_ZONE)
            ).date()
        except ZoneInfoNotFoundError:
            logger.error("Skipping installment reminder %s: invalid host timezone.", installment.pk)
            continue
        offset = (local_today - installment.due_date).days
        if offset not in NUDGE_OFFSETS:
            continue
        queued += int(queue_payment_due_reminder(installment))
    return queued

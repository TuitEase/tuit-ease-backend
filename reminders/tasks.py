from celery import shared_task
from django.utils import timezone

from bookings.services import expire_unpaid_bookings, release_unconfirmed_seats
from hosts.models import Host

from .messaging import send_message
from .models import Reminder
from .services import send_reminder
from .summary import build_host_summary, host_local_now


@shared_task
def dispatch_due_reminders(limit=500):
    """Runs every minute: send reminders whose time has come, then tidy up stale seats."""
    now = timezone.now()
    ids = list(
        Reminder.objects.filter(status=Reminder.Status.PENDING, scheduled_for__lte=now)
        .order_by("scheduled_for")
        .values_list("id", flat=True)[:limit]
    )
    sent = sum(1 for rid in ids if send_reminder(rid) == Reminder.Status.SENT)
    expire_unpaid_bookings(now)
    release_unconfirmed_seats(now)
    return {"due": len(ids), "sent": sent}


@shared_task
def send_host_daily_summaries():
    """Runs hourly: send each host their summary once per day at their chosen local hour."""
    now = timezone.now()
    sent = 0
    for host in Host.objects.filter(daily_summary_enabled=True).exclude(whatsapp_number=""):
        local = host_local_now(host, now)
        if local.hour != host.summary_hour or host.last_summary_date == local.date():
            continue
        result = send_message(host.whatsapp_number, build_host_summary(host, now), respect_opt_out=False)
        if result.ok:
            host.last_summary_date = local.date()
            host.save(update_fields=["last_summary_date"])
            sent += 1
    return sent

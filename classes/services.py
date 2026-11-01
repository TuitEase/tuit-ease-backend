from decimal import Decimal

from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone
from bookings.models import Booking

from .models import ClassEvent, Session


def live_classes(classes: QuerySet[ClassEvent]) -> QuerySet[ClassEvent]:
    """Published classes that still have a session in the future."""
    return classes.filter(is_published=True, sessions__starts_at__gte=timezone.now()).distinct()


def build_classes_capped_at_10(classes: QuerySet[ClassEvent]):
    now = timezone.now()
    sessions = (
        Session.objects.filter(
            class_event__is_published=True,
            starts_at__gte=now,
            starts_at__lte=now + timezone.timedelta(days=10),
        )
        .filter(class_event__in=classes)
        .select_related("class_event")
        .order_by("starts_at")[:10]
    )
    data = []
    for session in sessions:
        data.append(
            {
                "session_id": session.pk,
                "class_id": session.class_event.pk,
                "class_title": session.class_event.title,
                "starts_at": session.starts_at,
                "session_number": session.number,
                "session_total": session.class_event.sessions.count(),
                "location": session.venue or session.class_event.venue,
                "mode": session.class_event.mode,
            }
        )

    return data


def build_class_stats(host_cls: QuerySet[ClassEvent]):
    """Overview tiles. Students and money count live classes only, so a finished
    cohort never inflates today's numbers."""
    live = live_classes(host_cls)
    live_ids = list(live.values_list("pk", flat=True))

    bookings = Booking.objects.filter(
        class_event_id__in=live_ids,
        status__in=Booking.SEAT_HOLDING_STATUSES,
    ).aggregate(
        students_booked=Count("id", distinct=True),
        collected_money=Sum("amount_paid"),
    )

    return {
        "live_classes": len(live_ids),
        "drafts": host_cls.filter(is_published=False).count(),
        "past_classes": (
            host_cls.filter(is_published=True)
            .exclude(pk__in=live_ids)
            .count()
        ),
        "students_booked": bookings["students_booked"] or 0,
        "collected_money": bookings["collected_money"] or Decimal("0"),
    }

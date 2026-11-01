from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

from rest_framework.pagination import PageNumberPagination
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from classes.models import ClassEvent
from hosts.utils import normalize_phone

from .models import Booking, Student


def get_student(request, student_id):
    booking = Booking.objects.filter(class_event__host=request.user.host, student__pk=student_id).first()
    return booking.student

def paginate_queryset(request, serializer, data):
    paginator = PageNumberPagination()
    paginator.page_size = int(request.query_params.get("page_size", 10))
    page = paginator.paginate_queryset(data, request)
    data = serializer(page, many=True).data
    return paginator.get_paginated_response(data)

class BookingError(Exception):
    """A booking request that cannot be accepted (message is safe to show to the student)."""

def build_installments(booking, use_installments: bool):
    from payments.models import Installment

    ce = booking.class_event
    total = booking.amount_due
    today = timezone.localdate()
    count = ce.installment_count if (use_installments and ce.allow_installments and ce.installment_count > 1) else 1
    if total == 0:
        return []
    base = (total / count).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    items = []
    for n in range(1, count + 1):
        amount = base if n < count else total - base * (count - 1)
        items.append(
            Installment(
                booking=booking,
                number=n,
                amount=amount,
                due_date=today + timedelta(days=ce.installment_interval_days * (n - 1)),
            )
        )
    Installment.objects.bulk_create(items)
    return items


@transaction.atomic
def create_booking(class_event: ClassEvent, name: str, phone: str, email: str = "", use_installments: bool = False):
    """Create a booking, or a waitlist entry when the class is full."""
    if not class_event.is_published:
        raise BookingError("This class is not open for booking.")
    if not name.strip():
        raise BookingError("Please enter your name.")
    try:
        phone = normalize_phone(phone)
    except ValueError as exc:
        raise BookingError(str(exc)) from exc
    if use_installments and not class_event.allow_installments:
        raise BookingError("This class does not offer instalments.")

    # Serialize concurrent bookings for the same class (a real lock on PostgreSQL).
    locked = ClassEvent.objects.select_for_update().get(pk=class_event.pk)

    student, _ = Student.objects.get_or_create(phone=phone, defaults={"name": name.strip(), "email": email})
    if email and not student.email:
        student.email = email
        student.save(update_fields=["email"])

    if Booking.objects.filter(class_event=locked, student=student).exclude(status=Booking.Status.CANCELLED).exists():
        raise BookingError("You already have a booking for this class.")

    if locked.seats_left() > 0:
        status = Booking.Status.PENDING_PAYMENT
    elif locked.waitlist_enabled:
        status = Booking.Status.WAITLISTED
    else:
        raise BookingError("Sorry, this class is full.")

    try:
        booking = Booking.objects.create(class_event=locked, student=student, status=status, amount_due=locked.price)
    except IntegrityError as exc:
        raise BookingError("You already have a booking for this class.") from exc

    build_installments(booking, use_installments)

    if status == Booking.Status.WAITLISTED:
        _notify("waitlist_joined", booking)
    elif locked.price == 0:
        activate_booking(booking)
    return booking


def _notify(kind, booking, **extra):
    from reminders.services import send_templated

    transaction.on_commit(lambda: send_templated(kind, booking, extra=extra))


def activate_booking(booking: Booking):
    """The booking now holds a real seat (first payment received, or the class is free)."""
    from reminders.services import schedule_reminders

    if booking.status in (Booking.Status.ACTIVE, Booking.Status.CANCELLED):
        return booking
    booking.status = Booking.Status.ACTIVE
    booking.save(update_fields=["status"])
    schedule_reminders(booking)
    return booking


@transaction.atomic
def cancel_booking(booking: Booking):
    was_holding = booking.status in Booking.SEAT_HOLDING_STATUSES
    booking.status = Booking.Status.CANCELLED
    booking.save(update_fields=["status"])
    booking.reminders.filter(status="pending").update(status="skipped", error="booking cancelled")
    if was_holding:
        promote_waitlist(booking.class_event)
    return booking


def promote_waitlist(class_event: ClassEvent):
    """Offer freed seats to the people at the front of the waiting list."""
    promoted = []
    with transaction.atomic():
        locked = ClassEvent.objects.select_for_update().get(pk=class_event.pk)
        while locked.seats_left() > 0:
            nxt = locked.bookings.filter(status=Booking.Status.WAITLISTED).order_by("created_at").first()
            if not nxt:
                break
            nxt.status = Booking.Status.PENDING_PAYMENT
            nxt.waitlist_offered_at = timezone.now()
            nxt.save(update_fields=["status", "waitlist_offered_at"])
            promoted.append(nxt)
    for booking in promoted:
        if booking.amount_due == 0:
            activate_booking(booking)
        _notify("waitlist_offer", booking)
    return promoted


def expire_unpaid_bookings(now=None):
    """Release seats held by bookings that were never paid for."""
    now = now or timezone.now()
    cutoff = now - timedelta(minutes=settings.BOOKING_HOLD_MINUTES)
    stale = Booking.objects.filter(
        status=Booking.Status.PENDING_PAYMENT, amount_paid=0, created_at__lt=cutoff, amount_due__gt=0
    ).exclude(waitlist_offered_at__gt=cutoff)
    released = []
    for booking in stale:
        cancel_booking(booking)
        _notify("booking_expired", booking)
        released.append(booking)
    return released


def release_unconfirmed_seats(now=None, hours_before=24):
    """Free seats nobody has confirmed, for people who have not finished paying.

    Anyone who has paid in full keeps their seat; the host sees them as 'at risk' instead,
    because taking a seat from a paying student would mean a refund.
    """
    now = now or timezone.now()
    from classes.models import Session

    released = []
    sessions = Session.objects.filter(
        number=1,
        starts_at__gt=now,
        starts_at__lte=now + timedelta(hours=hours_before),
        class_event__require_seat_confirmation=True,
        class_event__waitlist_enabled=True,
    ).select_related("class_event")
    for session in sessions:
        candidates = session.class_event.bookings.filter(
            status=Booking.Status.ACTIVE, confirmed_at__isnull=True
        )
        for booking in candidates:
            if booking.payment_state == "paid":
                continue
            cancel_booking(booking)
            _notify("seat_released", booking)
            released.append(booking)
    return released

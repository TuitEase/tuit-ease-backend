from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.db.models import Q, Sum, Count
from django.utils import timezone
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination

from payments.models import Installment, Payment
from classes.models import ClassEvent, Session
from payments.services import PaymentError, initialize_payment, record_manual_payment, next_installment
from reminders.services import send_templated
from reminders.summary import (
    at_risk_bookings, build_host_summary, dashboard_stats, build_student_summary,
    build_student_booking_summary, build_payment_summary, build_student_message_summary
)
from reminders.models import Reminder
from reminders.tasks import dispatch_due_reminders

from .models import Attendance, Booking
from .services import cancel_booking, get_student, paginate_queryset


class StudentReminderMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Reminder
        fields = [
            "id", "kind", "status", 
            "channel", "sent_at"
        ]

class BookingSerializer(serializers.ModelSerializer):
    student_id = serializers.IntegerField(source="student.pk", read_only=True)
    student_name = serializers.CharField(source="student.name", read_only=True)
    student_phone = serializers.CharField(source="student.phone", read_only=True)
    payment_state = serializers.CharField(read_only=True)
    balance = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    confirmed = serializers.SerializerMethodField()
    session_attendance = serializers.ListField(read_only=True)

    class Meta:
        model = Booking
        fields = [
            "id", "reference", "student_id", "student_name", "student_phone", "status", "amount_due", "amount_paid", "balance",
            "payment_state", "confirmed", "created_at", "session_attendance"
        ]

    def get_confirmed(self, obj):
        return obj.confirmed_at is not None

class SessionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Session
        fields = [
            "id", "number", "venue",
            "meeting_link", "starts_at"
        ]

class StudentBookingSummarySerializer(serializers.ModelSerializer):
    class_event = serializers.SerializerMethodField()
    money = serializers.SerializerMethodField()
    next_installment = serializers.SerializerMethodField()
    seat_confirmed = serializers.SerializerMethodField()
    class Meta:
        model = Booking
        fields = [
            "id", "reference", 
            "status", "created_at",
            "class_event", "money",
            "next_installment", "seat_confirmed"
        ]

    def get_seat_confirmed(self, obj):
        return obj.confirmed_at is not None

    def get_next_installment(self, obj):
        next = next_installment(obj)
        if not next:
            return None
        return {
            "amount": next.amount, "status": next.status,
            "due_at": str(next.due_date)
        }

    def get_money(self, obj):
        return {
            "price": obj.amount_due,
            "paid": obj.amount_paid,
            "payment_state": obj.payment_state,
            "price_due": obj.balance
        }

    def get_class_event(self, obj):
        class_event = getattr(obj, "class_event", None)
        if not class_event:
            return {}

        sessions = dict({"all": SessionSerializer(class_event.sessions, many=True).data})
        sessions['total'] = class_event.sessions.count() or Decimal("0")
        sessions['attended'] = class_event.sessions.aggregate(
            sessions_attended=Count(
                "attendance",
                filter=Q(attendance__present=True)
            )
        )['sessions_attended']
        sessions['missed'] = class_event.sessions.aggregate(
            sessions_missed=Count(
                "attendance",
                filter=Q(attendance__present=False)
            )
        )['sessions_missed'] 

        return {
            "id": str(class_event.pk),
            "mode": class_event.mode,
            "is_paid": class_event.price != Decimal('0'),
            "title": class_event.title,
            "sessions": sessions,
            "next_session": SessionSerializer(class_event.next_session).data
        }

class StudentPaymentSerializer(serializers.ModelSerializer):
    class_title = serializers.SerializerMethodField()
    class Meta:
        model = Payment
        fields = [
            "id", 'created_at', 'paid_at', "method",
            "status", "reference", "class_title"
        ]

    def get_class_title(self, obj):
        return str(obj.booking.class_event.title) or None
    
def _host_booking(request, pk):
    return get_object_or_404(Booking.objects.select_related("student", "class_event__host"), pk=pk, class_event__host=request.user.host)


@api_view(["GET"])
def class_bookings(request, pk):
    ce = get_object_or_404(ClassEvent, pk=pk, host=request.user.host)
    qs = ce.bookings.select_related("student").exclude(status=Booking.Status.CANCELLED)
    return paginate_queryset(request, BookingSerializer, qs)


@api_view(["POST"])
def mark_paid(request, pk):
    booking = _host_booking(request, pk)
    try:
        amount = Decimal(str(request.data.get("amount", booking.balance)))
        record_manual_payment(booking, amount)
    except (InvalidOperation, PaymentError) as exc:
        message = str(exc) if isinstance(exc, PaymentError) else "Enter a valid amount."
        return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
    booking.refresh_from_db()
    return Response(BookingSerializer(booking).data)

def mark_message_handled(request, pk):
    try:
        reminder = Reminder.objects.get(pk=pk, status__in=[Reminder.Status.FAILED, Reminder.Status.SKIPPED])
    except Reminder.DoesNotExist:
        return Response({'detail': "Failed to mark message completed"}, status=404)

    if reminder.booking.class_event.host != request.user.host:
        return Response({'detail': "Failed to mark message completed"}, status=403)
    
    reminder.status = Reminder.Status.SENT
    reminder.channel = 'whatsapp'
    reminder.save(update_fields=['status'])
    return Response({'saved': True})

@api_view(['POST'])
def resend_now(request, pk):
    try:
        reminder = Reminder.objects.get(pk=pk, status__in=[Reminder.Status.FAILED, Reminder.Status.SKIPPED])
    except Reminder.DoesNotExist:
        return Response({'detail': "Failed to resend message"}, status=404)

    if reminder.booking.class_event.host != request.user.host:
        return Response({'detail': "Failed to send message"}, status=403)
    # update status so background job can pick it up again
    reminder.status = Reminder.Status.PENDING
    reminder.scheduled_for = timezone.now()
    reminder.save(update_fields=['status', "scheduled_for"])
    
    transaction.on_commit(lambda: dispatch_due_reminders.delay())

    return Response({'scheduled': True})

@api_view(["POST"])
def remind_now(request, pk):
    """Send a payment nudge or seat-confirmation reminder to a student."""
    booking = _host_booking(request, pk)
    if booking.balance > 0:
        inst = booking.installments.filter(status="pending").order_by("number").first()
        amount = inst.amount if inst else booking.balance
        # only remind if the payment is due
        if inst.due_date and inst.due_date > timezone.now().date():
            # don't send a reminder if the next installment isn't due yet
            # return true so the clint doesn't break on pending installment dates
            return Response({"sent": True})
        result = send_templated(
            "payment_due", booking, extra={"installment_amount": f"₦{amount:,.0f}", "due_phrase": "now"}
        )
    elif booking.class_event.require_seat_confirmation and booking.confirmed_at is None:
        result = send_templated("confirm_seat", booking)
    else:
        return Response({"detail": "This student has no payment or seat confirmation reminder due."}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"sent": bool(result and result.ok)})


@api_view(["POST"])
def cancel(request, pk):
    booking = _host_booking(request, pk)
    cancel_booking(booking)
    return Response(BookingSerializer(booking).data)


@api_view(["POST"])
def mark_attendance(request, session_id):
    """Body: {"marks": [{"booking": 12, "present": true}, ...]}"""
    session = get_object_or_404(Session, pk=session_id, class_event__host=request.user.host)
    for mark in request.data.get("marks", []):
        booking = get_object_or_404(Booking, pk=mark.get("booking"), class_event=session.class_event)
        Attendance.objects.update_or_create(
            booking=booking, session=session, defaults={"present": bool(mark.get("present"))}
        )
    return Response({"saved": True})


@api_view(["GET"])
def dashboard(request):
    host = request.user.host
    stats = dashboard_stats(host)
    risky = [
        {"booking": b.id, "student": b.student.name, "class": b.class_event.title, "reasons": reasons}
        for b, reasons in at_risk_bookings(host)
    ]
    return Response({"stats": stats, "at_risk": risky, "summary_preview": build_host_summary(host)})


@api_view(["GET"])
@permission_classes([AllowAny])
def public_booking(request, reference):
    booking = get_object_or_404(Booking.objects.select_related("class_event", "student"), reference=reference)
    return Response(
        {
            "class": booking.class_event.title,
            "status": booking.status,
            "amount_due": booking.amount_due,
            "amount_paid": booking.amount_paid,
            "balance": booking.balance,
            "payment_state": booking.payment_state,
            "installments": [
                {"number": i.number, "amount": i.amount, "due_date": i.due_date, "status": i.status}
                for i in booking.installments.all()
            ],
        }
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def public_pay(request, reference):
    booking = get_object_or_404(Booking, reference=reference)
    try:
        _, url = initialize_payment(booking)
    except PaymentError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"authorization_url": url})


def _ics_escape(value: str) -> str:
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _ics_stamp(value) -> str:
    return value.astimezone(dt_timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@api_view(["GET"])
@permission_classes([AllowAny])
def public_booking_calendar(request, reference):
    """A downloadable .ics of every session in a booking.

    The design promises an "add to calendar" button, so the calendar has to be a
    real URL the booking page and confirmation message can link to.
    """
    booking = get_object_or_404(
        Booking.objects.select_related("class_event", "class_event__host"), reference=reference
    )
    if booking.status == Booking.Status.CANCELLED:
        return Response({"detail": "This booking was cancelled."}, status=status.HTTP_404_NOT_FOUND)

    class_event = booking.class_event
    sessions = list(class_event.sessions.order_by("starts_at"))
    now = timezone.now().strftime("%Y%m%dT%H%M%SZ")
    location = class_event.venue if class_event.mode != "online" else class_event.meeting_link
    description = f"{class_event.title} with {class_event.host.business_name}."
    if class_event.group_link:
        description += f" Class group: {class_event.group_link}"

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//TuitEase//Class Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(class_event.title)}",
    ]
    total = len(sessions)
    for index, session in enumerate(sessions, start=1):
        summary = class_event.title if total == 1 else f"{class_event.title} ({index} of {total})"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{booking.reference}-{session.pk}@tuitease.app",
            f"DTSTAMP:{now}",
            f"DTSTART:{_ics_stamp(session.starts_at)}",
            f"DTEND:{_ics_stamp(session.ends_at)}",
            f"SUMMARY:{_ics_escape(summary)}",
            f"DESCRIPTION:{_ics_escape(description)}",
        ]
        if location:
            lines.append(f"LOCATION:{_ics_escape(location)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")

    body = "\r\n".join(lines) + "\r\n"
    response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="tuitease-{booking.reference}.ics"'
    return response


@api_view(['GET'])
def student_detail(request, pk):
    student = get_student(request, pk)
    if not student:
        return Response({'detail': "Invalid user ID"}, status=400)
    stats = build_student_summary(student)  
    return Response(stats, status=200)


@api_view(['GET'])
def student_bookings(request, pk):
    student = get_student(request, pk)
    if not student:
        return Response({'detail': "Invalid user ID"}, status=400)
    bookings = build_student_booking_summary(student)
    return paginate_queryset(request, StudentBookingSummarySerializer, bookings)
    

@api_view(["GET"])
def student_payment(request, pk):
    student = get_student(request, pk)
    if not student: 
        return Response({'detail': "Invalid user ID"}, status=400)
    return paginate_queryset(
        request, StudentPaymentSerializer, build_payment_summary(student)
    )

@api_view(['GET'])
def student_messages(request, pk):
    student = get_student(request, pk)
    if not student: 
        return Response({'detail': "Invalid user ID"}, status=400)

    return paginate_queryset(
        request, StudentReminderMessageSerializer, build_student_message_summary(student)
    )
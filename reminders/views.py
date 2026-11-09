from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.db import transaction
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.pagination import CursorPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import serializers

from bookings.models import Booking
from classes.models import ClassEvent
from . import templates
from .models import Reminder
from .services import booking_context
from .services import handle_inbound_message
from .tasks import dispatch_due_reminders




@api_view(["GET", "POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def whatsapp_webhook(request):
    """WhatsApp Cloud API webhook: verification handshake (GET) and inbound messages (POST)."""
    if request.method == "GET":
        ok = (
            settings.WHATSAPP_VERIFY_TOKEN
            and request.query_params.get("hub.mode") == "subscribe"
            and request.query_params.get("hub.verify_token") == settings.WHATSAPP_VERIFY_TOKEN
        )
        if ok:
            return HttpResponse(request.query_params.get("hub.challenge", ""))
        return HttpResponse(status=403)

    for entry in request.data.get("entry", []):
        for change in entry.get("changes", []):
            for msg in (change.get("value") or {}).get("messages", []):
                if msg.get("type") == "text":
                    handle_inbound_message(msg.get("from", ""), (msg.get("text") or {}).get("body", ""))
    return Response({"ok": True})


class MessageCursorPagination(CursorPagination):
    page_size = 10
    ordering = ("-created_at", "-pk")


def _host_reminders(request):
    queryset = Reminder.objects.filter(
        booking__class_event__host=request.user.host
    ).select_related("booking__student", "booking__class_event")
    class_value = request.query_params.get("class", "all")
    if class_value != "all":
        try:
            class_id = int(class_value)
        except (TypeError, ValueError):
            return None, Response(
                {"error": {"code": "invalid_class", "message": "Choose a valid class.", "fields": {"class": ["Invalid class ID."]}}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not ClassEvent.objects.filter(pk=class_id, host=request.user.host).exists():
            return None, Response(
                {"error": {"code": "class_not_found", "message": "Class not found.", "fields": {}}},
                status=status.HTTP_404_NOT_FOUND,
            )
        queryset = queryset.filter(booking__class_event_id=class_id)
    return queryset, None


def _message_kind_label(kind):
    return {
        "confirmation": "Booking confirmation",
        "confirm_seat": "Seat confirmation",
        "day_before": "Day before reminder",
        "hour_before": "Hour before reminder",
        "thank_you": "Thank you",
        "payment_due": "Payment reminder",
        "waitlist_offer": "Waiting-list offer",
        "class_anouncement": "Class announcement",
    }.get(kind, kind.replace("_", " ").capitalize())


def _issue_state(reminder):
    if reminder.status == Reminder.Status.SENT and reminder.channel == "sms":
        return "sms_fallback"
    return "failed"


@api_view(["GET"])
def messages_summary(request):
    reminders, error = _host_reminders(request)
    if error:
        return error

    host = request.user.host
    local_now = timezone.localtime(timezone.now(), timezone=ZoneInfo(host.timezone or "Africa/Lagos"))
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    host_reminders = Reminder.objects.filter(booking__class_event__host=host)
    needs_attention = reminders.filter(handled_at__isnull=True).filter(
        Q(status=Reminder.Status.FAILED)
        | Q(status=Reminder.Status.SENT, channel="sms")
    ).count()
    sent_today = host_reminders.filter(
        status=Reminder.Status.SENT,
        sent_at__gte=local_midnight,
    ).count()
    scheduled = reminders.filter(
        status=Reminder.Status.PENDING,
        scheduled_for__gte=timezone.now(),
    ).count()
    last_30 = reminders.filter(created_at__gte=timezone.now() - timezone.timedelta(days=30)).aggregate(
        sent=Count("id", filter=Q(status=Reminder.Status.SENT)),
        total=Count("id", filter=Q(status__in=[Reminder.Status.SENT, Reminder.Status.FAILED])),
    )
    sent_percent = round(last_30["sent"] * 100 / last_30["total"], 2) if last_30["total"] else 0
    return Response(
        {
            "needs_attention": needs_attention,
            "sent_today": sent_today,
            "daily_limit": settings.MESSAGE_CAP_PER_DAY,
            "messages_remaining": max(settings.MESSAGE_CAP_PER_DAY - sent_today, 0),
            "sent_percent_30d": sent_percent,
            "scheduled": scheduled,
            "delivery_metric_note": "Provider accepted; delivery receipts are not configured.",
        }
    )


class MessageIssueSerializer(serializers.ModelSerializer):
    class_id = serializers.IntegerField(source="booking.class_event_id", read_only=True)
    class_title = serializers.CharField(source="booking.class_event.title", read_only=True)
    student_id = serializers.IntegerField(source="booking.student_id", read_only=True)
    student_name = serializers.CharField(source="booking.student.name", read_only=True)
    student_phone = serializers.CharField(source="booking.student.phone", read_only=True)
    occurred_at = serializers.DateTimeField(source="sent_at", read_only=True)
    state = serializers.SerializerMethodField()
    reason_code = serializers.SerializerMethodField()
    reason_text = serializers.SerializerMethodField()
    can_retry = serializers.SerializerMethodField()

    class Meta:
        model = Reminder
        fields = [
            "id", "class_id", "class_title", "student_id", "student_name",
            "student_phone", "kind", "occurred_at", "state", "reason_code",
            "reason_text", "can_retry",
        ]

    def get_state(self, obj):
        return _issue_state(obj)

    def get_reason_code(self, obj):
        return "sms_fallback" if _issue_state(obj) == "sms_fallback" else "delivery_failed"

    def get_reason_text(self, obj):
        if _issue_state(obj) == "sms_fallback":
            return "WhatsApp could not deliver this message, so it was sent by SMS instead."
        return "The message could not be sent. Check the number or try sending again."

    def get_can_retry(self, obj):
        return obj.status == Reminder.Status.FAILED and obj.handled_at is None


@api_view(["GET"])
def messages_issues(request):
    reminders, error = _host_reminders(request)
    if error:
        return error
    reminders = reminders.filter(handled_at__isnull=True).filter(
        Q(status=Reminder.Status.FAILED)
        | Q(status=Reminder.Status.SENT, channel="sms")
    ).order_by("-created_at", "-pk")
    paginator = MessageCursorPagination()
    page = paginator.paginate_queryset(reminders, request)
    serializer = MessageIssueSerializer(page, many=True)
    return paginator.get_paginated_response(serializer.data)


class MessageActivitySerializer(serializers.ModelSerializer):
    class_id = serializers.IntegerField(source="booking.class_event_id", read_only=True)
    class_title = serializers.CharField(source="booking.class_event.title", read_only=True)
    recipient_label = serializers.CharField(source="booking.student.name", read_only=True)
    kind_label = serializers.SerializerMethodField()
    occurred_at = serializers.DateTimeField(source="sent_at", read_only=True)
    delivery_status = serializers.SerializerMethodField()
    delivered = serializers.SerializerMethodField()
    failed = serializers.SerializerMethodField()
    sms_fallback = serializers.SerializerMethodField()

    class Meta:
        model = Reminder
        fields = [
            "id", "class_id", "class_title", "kind", "kind_label",
            "recipient_label", "occurred_at", "scheduled_for", "delivery_status",
            "delivered", "failed", "sms_fallback",
        ]

    def get_kind_label(self, obj):
        return _message_kind_label(obj.kind)

    def get_delivery_status(self, obj):
        if obj.status == Reminder.Status.PENDING or obj.status == Reminder.Status.SENDING:
            return "scheduled"
        if obj.status == Reminder.Status.FAILED:
            return "failed"
        if obj.status == Reminder.Status.SKIPPED:
            return "skipped"
        return "sms_fallback" if obj.channel == "sms" else "sent"

    def get_delivered(self, obj):
        return int(obj.status == Reminder.Status.SENT and obj.channel == "whatsapp")

    def get_failed(self, obj):
        return int(obj.status == Reminder.Status.FAILED)

    def get_sms_fallback(self, obj):
        return int(obj.status == Reminder.Status.SENT and obj.channel == "sms")


@api_view(["GET"])
def messages_activity(request):
    reminders, error = _host_reminders(request)
    if error:
        return error
    activity_status = request.query_params.get("status", "all")
    if activity_status == "delivered":
        reminders = reminders.filter(status=Reminder.Status.SENT, channel="whatsapp")
    elif activity_status == "failed":
        reminders = reminders.filter(status=Reminder.Status.FAILED)
    elif activity_status == "scheduled":
        reminders = reminders.filter(status__in=[Reminder.Status.PENDING, Reminder.Status.SENDING])
    elif activity_status not in {"all", "partial"}:
        return Response(
            {"error": {"code": "invalid_status", "message": "Choose a valid message status.", "fields": {"status": ["Invalid status."]}}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if activity_status == "partial":
        reminders = reminders.filter(status=Reminder.Status.SENT, channel="sms")
    reminders = reminders.order_by("-created_at", "-pk")
    paginator = MessageCursorPagination()
    page = paginator.paginate_queryset(reminders, request)
    return paginator.get_paginated_response(MessageActivitySerializer(page, many=True).data)


@api_view(["GET"])
def messages_previews(request):
    class_value = request.query_params.get("class")
    try:
        class_id = int(class_value)
    except (TypeError, ValueError):
        return Response(
            {"error": {"code": "invalid_class", "message": "Choose a class to preview.", "fields": {"class": ["A class ID is required."]}}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    class_event = get_object_or_404(ClassEvent, pk=class_id, host=request.user.host)
    booking = (
        Booking.objects.filter(class_event=class_event, status=Booking.Status.ACTIVE)
        .select_related("student", "class_event__host")
        .order_by("created_at")
        .first()
    )
    if not booking:
        return Response({
            "confirmation": None,
            "day_before": None,
            "hour_before": None,
            "sample_student": None,
        })

    context = booking_context(booking)
    previews = {
        kind: {
            "rendered_text": templates.render(kind, class_event.host, context),
            "send_time_label": label,
        }
        for kind, label in (
            ("confirmation", "When a booking is confirmed"),
            ("day_before", "One day before class"),
            ("hour_before", "One hour before class"),
        )
    }
    return Response({**previews, "sample_student": booking.student.name})


@api_view(["GET"])
def announcement_preview(request, pk):
    class_event = get_object_or_404(ClassEvent, pk=pk, host=request.user.host)
    text = (request.query_params.get("text") or "").strip()
    if len(text) > 500:
        return Response(
            {"error": {"code": "invalid_text", "message": "Keep your message within 500 characters.", "fields": {"text": ["Maximum length is 500 characters."]}}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    student_id = request.query_params.get("student_id")
    bookings = Booking.objects.filter(
        class_event=class_event,
        status=Booking.Status.ACTIVE,
    ).select_related("student")
    if student_id:
        bookings = bookings.filter(student_id=student_id)
    booking = bookings.order_by("created_at").first()
    if not booking:
        return Response(
            {"error": {"code": "no_recipients", "message": "This class has no active students to preview.", "fields": {}}},
            status=status.HTTP_404_NOT_FOUND,
        )
    first_name = booking.student.name.split()[0] if booking.student.name else "there"
    host_first_name = class_event.host.business_name.split()[0] if class_event.host.business_name else "Your host"
    rendered = (
        f"Hi {first_name}, an update about {class_event.title}:"
        + (f"\n{text}" if text else "")
        + f"\n\n{host_first_name}"
    )
    return Response({
        "rendered_text": rendered,
        "template_name": "class_update",
        "in_template": False,
        "template_approved": False,
    })


@api_view(["POST"])
def retry_message(request, pk):
    updated = Reminder.objects.filter(
        pk=pk,
        booking__class_event__host=request.user.host,
        status=Reminder.Status.FAILED,
        handled_at__isnull=True,
    ).update(status=Reminder.Status.PENDING, scheduled_for=timezone.now())

    if not updated:
        return Response(
            {"error": {"code": "message_not_retryable", "message": "This message cannot be retried.", "fields": {}}},
            status=status.HTTP_404_NOT_FOUND,
        )

    transaction.on_commit(lambda: dispatch_due_reminders.delay())
    return Response({"scheduled": True})


@api_view(["POST"])
def handle_message(request, pk):
    updated = Reminder.objects.filter(
        pk=pk,
        booking__class_event__host=request.user.host,
        handled_at__isnull=True,
    ).filter(
        Q(status=Reminder.Status.FAILED)
        | Q(status=Reminder.Status.SENT, channel="sms")
    ).update(handled_at=timezone.now())
    if not updated:
        return Response(
            {"error": {"code": "message_not_found", "message": "Message not found.", "fields": {}}},
            status=status.HTTP_404_NOT_FOUND,
        )
    return Response({"handled": True})

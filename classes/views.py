from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.pagination import PageNumberPagination
from django.conf import settings
from django.utils import timezone
from django.db import transaction
from django.db.models import Exists, OuterRef, Count, Q, F

from bookings.models import Booking
from bookings.views import BookingSerializer
from bookings.services import BookingError, create_booking, paginate_queryset
from payments.services import PaymentError, initialize_payment
from reminders.summary import build_reminder_stats
from reminders.models   import Reminder

from .models import ClassEvent, Session
from .services import build_class_stats, build_classes_capped_at_10

from decimal import Decimal

class ClassReminderActivity(serializers.ModelSerializer):
    class_id = serializers.IntegerField(source='booking.class_event.pk')
    class_name = serializers.CharField(source='booking.class_event.title')

    student_name = serializers.CharField(source="booking.student.name")
    student_id = serializers.IntegerField(source='booking.student.pk')
    student_phone = serializers.CharField(source='booking.student.phone')
    class Meta:
        model = Reminder
        fields = [
            "id", "created_at",
            "class_id", "class_name",
            "kind", "status", "channel",
            "student_name", 'student_id',
            "student_phone"
        ]

class SessionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Session
        fields = ["id", "number", "starts_at", "duration_minutes", "replay_link", "meeting_link", "venue"]
        read_only_fields = ["id", "number"]

class ClassEventSerializer(serializers.ModelSerializer):
    sessions = SessionSerializer(many=True, required=False)
    status = serializers.SerializerMethodField()
    seats = serializers.SerializerMethodField()
    next_session = serializers.SerializerMethodField()
    flags = serializers.SerializerMethodField()
    message_audience = serializers.SerializerMethodField()

    class Meta:
        model = ClassEvent
        fields = [
            "id", "title", "slug", "description", "price", "capacity", "currency", "mode", "meeting_link", "venue",
            "venue_map_link", "group_link", "is_published", "waitlist_enabled", "allow_installments", "installment_count",
            "installment_interval_days", "require_seat_confirmation", "platform_percent", "sessions", "seats", "status",
            "next_session", "flags", "message_audience",
        ]
        read_only_fields = ["id", "slug", "currency", "status", "platform_percent"]

    def _waitlist_count(self, obj):
        value = getattr(obj, "waitlist_count", None)
        if value is not None:
            return value
        return obj.bookings.filter(status=Booking.Status.WAITLISTED).count()

    def _booked_count(self, obj):
        value = getattr(obj, "number_booked", None)
        if value is not None:
            return value
        return obj.seats_taken()

    def _has_future(self, obj):
        value = getattr(obj, "has_future", None)
        if value is not None:
            return value
        return obj.sessions.filter(starts_at__gte=timezone.now()).exists()

    def get_flags(self, obj):
        flags = []
        waitlist = self._waitlist_count(obj)
        over_due_count = 0

        if obj.allow_installments:
            if obj.created_at < timezone.now() - timezone.timedelta(days=obj.installment_interval_days):
                over_due_count = obj.bookings.filter(amount_due__gt=Decimal("0")).count()

        if over_due_count > 0:
            flags.append(
                {"code": "overdue_instalments", "count": over_due_count}
            )
        if waitlist > 0:
            flags.append(
                {"code": "waitlist", "count": waitlist}
            )
        return flags

    def get_next_session(self, obj):
        return SessionSerializer(obj.next_session).data
    
    def get_seats(self, obj):
        return {
            "capacity": obj.capacity,
            "seats_left": obj.seats_left(),
            "booked": self._booked_count(obj),
            "waitlist": self._waitlist_count(obj),
            "is_full": obj.seats_left() == 0 
        }

    def get_message_audience(self, obj):
        return {
            "students": getattr(obj, "active_student_count", 0),
            "waiting_list": self._waitlist_count(obj),
        }

    def get_status(self, obj):
        if self._has_future(obj):
            return "live"
        return "ended"


    def validate(self, attrs):
        host = self.context["request"].user.host
        price = attrs.get("price", getattr(self.instance, "price", 0))
        published = attrs.get("is_published", getattr(self.instance, "is_published", True))
        if published and price and price > 0:
            if not host.payout_ready:
                raise serializers.ValidationError(
                    {"is_published": "Add your payout account to publish paid classes. You can save this as a draft."}
                )
            # Freeze the rate the first time a paid class goes live. Drafts keep
            # tracking the setting; a published class never changes price later.
            if getattr(self.instance, "platform_percent", None) is None:
                attrs["platform_percent"] = Decimal(str(settings.PLATFORM_FEE_PERCENT))
        mode = attrs.get("mode", getattr(self.instance, "mode", "online"))
        if mode == "offline" and not attrs.get("venue", getattr(self.instance, "venue", "")):
            raise serializers.ValidationError({"venue": "Offline classes need a venue."})
        return attrs

    def create(self, validated_data):
        sessions = validated_data.pop("sessions", [])
        instance = ClassEvent.objects.create(host=self.context["request"].user.host, **validated_data)
        for n, s in enumerate(sessions, start=1):
            Session.objects.create(class_event=instance, number=n, **s)
        return instance

    def update(self, instance, validated_data):
        validated_data.pop("sessions", None)  # sessions are managed through their own endpoint
        return super().update(instance, validated_data)

class OverViewSerializer(serializers.Serializer):
    stats = serializers.DictField()
    upcoming_classes = serializers.ListField()
    attention = serializers.ListField()
    generated_at = serializers.DateTimeField()


class HostClassPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 50



class ClassEventViewSet(viewsets.ModelViewSet):
    serializer_class = ClassEventSerializer
    pagination_class = HostClassPagination

    def get_queryset(self):
        return (
            ClassEvent.objects.filter(
            host=self.request.user.host).prefetch_related("sessions", "bookings", "bookings__reminders")
            .annotate(
                has_future=Exists(
                    Session.objects.filter(
                        class_event=OuterRef("pk"),
                        starts_at__gte=timezone.now()
                    )
                ),
                waitlist_count=Count(
                    "bookings", 
                    filter=Q(waitlist_enabled=True, bookings__status__in=[Booking.Status.WAITLISTED])
                ),
                active_student_count=Count(
                    "bookings",
                    filter=Q(bookings__status=Booking.Status.ACTIVE),
                    distinct=True,
                ),
                number_booked=Count(
                    "bookings",
                    filter=Q(bookings__status__in=Booking.SEAT_HOLDING_STATUSES)
                )
            )
            .order_by("-created_at")
        )

    def save_reminder(self, booking, message, kind, scheduled_for = timezone.now()):
        return Reminder.objects.create(
            booking=booking, kind=kind, student=booking.student,
            scheduled_for=scheduled_for, message_body=message
        )
    
    @action(detail=True, methods=['POST'], url_path='reminders/send')
    def message_class(self, request, *args, **kwargs):
        MESSAGE_CAP_PER_DAY = settings.MESSAGE_CAP_PER_DAY
        ce = self.get_object()
        total_sent_today = ce.bookings.aggregate(
            total=Count(
                'reminders',
                filter=Q(
                    reminders__sent_at__gte=timezone.now().replace(hour=0, minute=0, second=0, microsecond=0),
                    reminders__status=Reminder.Status.SENT
                )
            )
        )
        total = total_sent_today['total'] or 0
        if total >= MESSAGE_CAP_PER_DAY:
            return Response({"detail": "Mex message for today exceeded, try again tomorrow"})

        bookings = ce.bookings.all()
        with transaction.atomic():
            for booking in bookings:
                if booking.status != Booking.Status.ACTIVE:
                    continue
                message = request.data.get("message", "")
                if not message:
                    return Response({"detail": "Message is required"}, status=status.HTTP_400_BAD_REQUEST)
                transaction.on_commit(lambda b=booking, m=message: self.save_reminder(b, m, Reminder.Kind.CLASS_ANOUCEMENT))
        
        return Response({"detail": "Message sent to all students"}, status=status.HTTP_201_CREATED)
        

    @action(detail=True, methods=['GET'], url_path='reminders/activity')
    def get_class_reminders_activities(self, request, *args, **kwargs):
        booking_ids = self.get_object().bookings.values_list('id', flat=True)
        reminders = Reminder.objects.exclude(status__in=[Reminder.Status.PENDING, Reminder.Status.SENDING]).filter(booking__in=booking_ids)
        return paginate_queryset(request, ClassReminderActivity, reminders)

    @action(detail=True, methods=['GET'], url_path='reminders/stats')
    def get_class_reminders(self, request, *args, **kwargs):
        ce = self.get_object()
        bookings = ce.bookings.all()
        return Response(build_reminder_stats(bookings))
    
    @action(detail=False, methods=['GET'], url_path='reminders/stats')
    def get_reminders(self, request, *args, **kwargs):
        ce = self.get_queryset().values_list("id", flat=True)
        bookings = Booking.objects.filter(class_event_id__in=ce)
        stats = build_reminder_stats(bookings)
        
        return Response(stats)


    @action(detail=True, methods=['GET'], url_path="students")
    def class_members(self, request, *args, **kwargs):
        ce = self.get_object()
        bookings = ce.bookings.select_related("student")
        paginator = PageNumberPagination()
        paginator.page_size = request.query_params.get("page_size", 20)
        page  = paginator.paginate_queryset(bookings, request)
        se = BookingSerializer(page, many=True)
        return paginator.get_paginated_response(se.data)

    @action(detail=False, methods=['GET'], url_path='overview')
    def overview(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        stats = build_class_stats(queryset)
        up_cls = build_classes_capped_at_10(queryset)
        return Response(OverViewSerializer({
            "stats": stats,
            "generated_at": str(timezone.now()),
            "upcoming_classes": up_cls,
            "attention": ""
        }).data)

    
    @action(detail=True, methods=["post"])
    def sessions(self, request, pk=None):
        class_event = self.get_object()
        ser = SessionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        last = class_event.sessions.order_by("-number").first()
        session = Session.objects.create(
            class_event=class_event, number=(last.number + 1 if last else 1), **ser.validated_data
        )
        return Response(SessionSerializer(session).data, status=status.HTTP_201_CREATED)

    def _renumber_sessions(self, class_event):
        """Keep number as 1..n in date order after a delete or date change."""
        with transaction.atomic():
            # Park rows outside the real range so the unique constraint cannot collide.
            Session.objects.filter(class_event=class_event).update(number=F("number") + 10000)
            for number, session in enumerate(
                class_event.sessions.order_by("starts_at", "id"), start=1
            ):
                Session.objects.filter(pk=session.pk).update(number=number)

    @action(detail=True, methods=['PATCH', "DELETE"], url_path=r"sessions/(?P<session_id>\d+)")
    def session_patch_delete(self, request, pk=None, session_id=None):
        session = self.get_object().sessions.filter(pk=session_id).first()
        if not session:
            return Response({"detail": "Session not found in DB"}, status=404)
        if request.method in ("DELETE", "delete"):
            if session.attendance.exists():
                return Response(
                    {"detail": "This session has attendance. Keep it or remove the marks first."},
                    status=409
                )
            session.delete()
            self._renumber_sessions(self.get_object())
            session.delete()
            return Response(status=204)
        ser = SessionSerializer(session, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        saved = ser.save()
        if "starts_at" in ser.validated_data:
            self._renumber_sessions(saved.class_event)
        return Response(SessionSerializer(saved).data, status=200)

class PublicBookThrottle(ScopedRateThrottle):
    scope = "public_booking"


def _public_class_payload(ce):
    return {
        "title": ce.title,
        "slug": ce.slug,
        "description": ce.description,
        "host": ce.host.business_name,
        "price": ce.price,
        "currency": ce.currency,
        "mode": ce.mode,
        "venue": ce.venue if ce.mode != "online" else "",
        "seats_left": ce.seats_left(),
        "waitlist_enabled": ce.waitlist_enabled,
        "group_link": ce.group_link,
        "allow_installments": ce.allow_installments,
        "installment_count": ce.installment_count if ce.allow_installments else 1,
        "sessions": SessionSerializer(ce.sessions.all(), many=True).data,
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def public_class(request, slug):
    try:
        ce = ClassEvent.objects.select_related("host").get(slug=slug, is_published=True)
    except ClassEvent.DoesNotExist:
        return Response({"detail": "Class not found."}, status=status.HTTP_404_NOT_FOUND)
    return Response(_public_class_payload(ce))


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([PublicBookThrottle])
def public_book(request, slug):
    """A student books a class. Returns a Paystack link when payment is needed."""
    try:
        ce = ClassEvent.objects.select_related("host").get(slug=slug, is_published=True)
    except ClassEvent.DoesNotExist:
        return Response({"detail": "Class not found."}, status=status.HTTP_404_NOT_FOUND)
    try:
        booking = create_booking(
            ce,
            name=request.data.get("name") or "",
            phone=request.data.get("phone") or "",
            email=request.data.get("email") or "",
            use_installments=bool(request.data.get("use_installments")),
        )
    except BookingError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    body = {"booking": str(booking.reference), "status": booking.status}
    if booking.status == Booking.Status.PENDING_PAYMENT and booking.amount_due > 0:
        try:
            _, url = initialize_payment(booking)
            body["authorization_url"] = url
        except PaymentError as exc:
            body["payment_error"] = str(exc)  # booking exists; the student can retry from the pay page
    return Response(body, status=status.HTTP_201_CREATED)

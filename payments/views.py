import json
import logging
from decimal import Decimal
from datetime import date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rest_framework import serializers
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, Sum, F, Q, OuterRef
from django.db.models.functions import TruncMonth
from django.utils import timezone

from bookings.services import paginate_queryset
from bookings.models import Booking
from classes.models import ClassEvent, Session
from reminders import templates
from reminders.messaging import payment_template_is_configured
from reminders.services import booking_context, queue_payment_due_reminder
from reminders.tasks import dispatch_due_reminders

from . import paystack
from .models import WebhookEvent, Payment, Installment
from .services import apply_successful_payment
from .fees import fee_preview, percent_text
from .tasks import phrase_for

logger = logging.getLogger(__name__)

class PendingPaymentSerializer(serializers.ModelSerializer):
    student_name = serializers.CharField(source="booking.student.name")
    student_id = serializers.IntegerField(source="booking.student.pk")
    booking_id = serializers.IntegerField(source="booking.pk")
    class_name = serializers.CharField(source="booking.class_event.title")
    class_id = serializers.IntegerField(source="booking.class_event.pk")
    class Meta: 
        model = Installment
        fields = [
            "id", "amount", "due_date", 
            "student_name", "student_id", "booking_id",
            "class_name", "class_id"
        ]
    
class ClassbyClassSerializer(serializers.ModelSerializer):
    class_id = serializers.IntegerField(source="pk", read_only=True)
    is_paid = serializers.SerializerMethodField()
    total_students = serializers.IntegerField(read_only=True)
    total_paid =serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    amount_over_due = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    percentage_collected = serializers.SerializerMethodField()
    class Meta:
        model = ClassEvent
        fields = [
            "class_id", "title", "total_students", "is_paid", "price",
            "total_paid", "amount_over_due", "percentage_collected"
        ]

    def get_percentage_collected(self, obj):
        if obj.price > Decimal("0"):
            return (obj.total_paid or Decimal("0.00")) / obj.price * 100
        return None

    def get_is_paid(self, obj):
        return obj.price > Decimal("0")

class PaymentDetailSerializer(serializers.ModelSerializer):
    student_name = serializers.CharField(source='booking.student.name')
    class_name = serializers.CharField(source='booking.class_event.title')
    class_id = serializers.IntegerField(source='booking.class_event.pk')
    booking_id = serializers.IntegerField(source='booking.pk')
    host_receives = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    class Meta:
        model = Payment
        fields = [
            "id", "amount", "status", "method",
            "reference", "paid_at",
            "platform_fee", "processing_fee", "host_receives", "platform_percent",
            "student_name", "booking_id", "class_name", "class_id"
        ]


@api_view(["GET"])
def pending_payment_detail(request):
    booking_ids = Booking.objects.filter(class_event__host=request.user.host, amount_due__gt=Decimal("0")).values_list('id', flat=True)
    installments = Installment.objects.filter(booking__in=booking_ids, status=Installment.Status.PENDING)
    return paginate_queryset(request, PendingPaymentSerializer, installments)

@api_view(['GET'])
def payment_detail_cls_by_cls(request):
    cs = ClassEvent.objects.filter(host=request.user.host).annotate(
        total_students=Count(
            "bookings", distinct=True
        ),
        total_paid=Sum(
            "bookings__installments__amount",
            filter=Q(
                bookings__installments__status=Installment.Status.PAID
            )
        ),
        amount_over_due=Sum(
            "bookings__installments__amount",
            filter=Q(
                bookings__installments__due_date__lt=timezone.now(),
                bookings__installments__status=Installment.Status.PENDING
            )
        )
    )

    return paginate_queryset(request, ClassbyClassSerializer, cs)

@api_view(['GET'])
def payment_detail(request):
    booking_ids = (
        Booking.objects.filter(class_event__host=request.user.host)
        .values_list("id", flat=True)
    )
    payments = (
        Payment.objects.filter(booking__in=booking_ids)
        .exclude(status=Payment.Status.PENDING)
    )

    return paginate_queryset(request, PaymentDetailSerializer, payments)


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def paystack_webhook(request):
    """Paystack calls this when a payment succeeds. Signature-checked and idempotent."""
    raw = request.body
    if not paystack.valid_signature(raw, request.headers.get("x-paystack-signature", "")):
        return Response(status=status.HTTP_401_UNAUTHORIZED)
    try:
        payload = json.loads(raw)
    except ValueError:
        return Response(status=status.HTTP_400_BAD_REQUEST)

    event = payload.get("event", "")
    data = payload.get("data") or {}
    reference = data.get("reference", "")
    record, created = WebhookEvent.objects.get_or_create(
        key=f"{event}:{reference}", defaults={"event": event, "payload": payload}
    )
    if not created and record.processed:
        return Response({"ok": True, "duplicate": True})

    if event == "charge.success":
        apply_successful_payment(reference, amount_kobo=data.get("amount"))
    record.processed = True
    record.save(update_fields=["processed"])
    return Response({"ok": True})


@api_view(["GET"])
@permission_classes([AllowAny])
def verify_payment(request):
    """The student's return page asks us to double-check a payment with Paystack."""
    reference = request.query_params.get("reference", "")
    if not reference:
        return Response({"detail": "Missing reference."}, status=status.HTTP_400_BAD_REQUEST)
    try:
        data = paystack.verify_transaction(reference)
    except paystack.PaystackError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    if data.get("status") == "success":
        payment = apply_successful_payment(reference, amount_kobo=data.get("amount"))
        return Response({"status": "success" if payment else "mismatch"})
    return Response({"status": data.get("status", "unknown")})


@api_view(["GET"])
def fee_preview_view(request):
    percent = None
    class_id = request.query_params.get("class_id")
    if class_id:
        try:
            class_event = ClassEvent.objects.get(pk=class_id, host=request.user.host)
        except (ClassEvent.DoesNotExist, ValueError):
            return Response(
                {"error": {"code": "not_found", "message": "Class not found."}},
                status=status.HTTP_404_NOT_FOUND,
            )
        percent = class_event.effective_platform_percent
    try:
        return Response(fee_preview(request.query_params.get("amount", ""), percent))
    except ValueError as exc:
        return Response({"error": {"code": "invalid_amount", "message": str(exc)}}, status=400)


# Prices the public pricing page uses to show what a host keeps. They are only
# examples; the live numbers always come from fees.breakdown so marketing never
# drifts from what the host actually receives.
PRICING_EXAMPLE_AMOUNTS = ("5000", "20000", "50000", "100000")


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def pricing_view(request):
    """Public fee rate and worked examples for the marketing and pricing pages."""
    return Response(
        {
            "currency": "NGN",
            "platform_percent": percent_text(),
            "examples": [fee_preview(amount) for amount in PRICING_EXAMPLE_AMOUNTS],
        }
    )


ZERO = Decimal("0.00")
RANGES = {"this_month", "last_3_months", "all"}


def _error(code, message, status_code, fields=None):
    return Response(
        {"error": {"code": code, "message": message, "fields": fields or {}}},
        status=status_code,
    )


def _host_timezone(host):
    try:
        return ZoneInfo(host.timezone or settings.TIME_ZONE)
    except ZoneInfoNotFoundError:
        return None


def _period(request, zone):
    range_name = request.query_params.get("range", "this_month")
    if range_name not in RANGES:
        return None, _error(
            "invalid_range",
            "Choose this_month, last_3_months, or all.",
            status.HTTP_400_BAD_REQUEST,
            {"range": "Unsupported date range."},
        )

    now = timezone.now().astimezone(zone)
    today = now.date()
    start = None
    if range_name == "this_month":
        start = today.replace(day=1)
    elif range_name == "last_3_months":
        month_index = today.year * 12 + today.month - 1 - 2
        start = date(month_index // 12, month_index % 12 + 1, 1)
    return {
        "name": range_name,
        "start": start,
        "today": today,
        "now": now,
        "end": now,
    }, None


def _local_datetime(day, zone):
    return datetime.combine(day, time.min, tzinfo=zone)


def _payment_period(queryset, period, zone):
    queryset = queryset.filter(status=Payment.Status.SUCCESS)
    if period["start"]:
        queryset = queryset.filter(paid_at__gte=_local_datetime(period["start"], zone))
    return queryset.filter(paid_at__lte=period["end"])


def _overdue_installments(
    host,
    today,
    class_id=None,
    due_start=None,
    due_end=None,
    overdue_only=True,
):
    query = Installment.objects.filter(
        booking__class_event__host=host,
        booking__status__in=[Booking.Status.ACTIVE, Booking.Status.PENDING_PAYMENT],
        status=Installment.Status.PENDING,
    ).select_related(
        "booking__student", "booking__class_event"
    ).order_by("booking_id", "due_date", "number", "pk")
    if class_id is not None:
        query = query.filter(booking__class_event_id=class_id)

    remaining_by_booking = {}
    allocated = []
    for installment in query:
        booking = installment.booking
        remaining = remaining_by_booking.setdefault(
            booking.pk,
            max(booking.amount_due - booking.amount_paid, ZERO),
        )
        amount = min(installment.amount, remaining)
        remaining_by_booking[booking.pk] = remaining - amount
        if amount <= ZERO:
            continue
        if due_start and installment.due_date < due_start:
            continue
        if due_end and installment.due_date >= due_end:
            continue
        if overdue_only and installment.due_date >= today:
            continue
        allocated.append({
            "installment": installment,
            "booking": booking,
            "amount": amount,
        })
    return allocated


def _validate_class_id(request, host):
    raw = request.query_params.get("class_id")
    if raw in (None, ""):
        return None, None
    try:
        class_id = int(raw)
    except (TypeError, ValueError):
        return None, _error(
            "invalid_class",
            "Choose a valid class.",
            status.HTTP_400_BAD_REQUEST,
            {"class_id": "Must be a class ID."},
        )
    if not ClassEvent.objects.filter(pk=class_id, host=host).exists():
        return None, _error("class_not_found", "Class not found.", status.HTTP_404_NOT_FOUND)
    return class_id, None


def _page(request, rows, page_size=20):
    try:
        page = max(int(request.query_params.get("page", "1")), 1)
        size = min(max(int(request.query_params.get("page_size", str(page_size))), 1), 100)
    except ValueError:
        page, size = 1, page_size
    start = (page - 1) * size
    return {
        "count": len(rows),
        "next": page + 1 if start + size < len(rows) else None,
        "previous": page - 1 if page > 1 and start < len(rows) else None,
        "results": rows[start:start + size],
    }


def _overdue_payload(record, today):
    installment = record["installment"]
    booking = record["booking"]
    return {
        "installment_id": installment.pk,
        "booking_id": booking.pk,
        "class_id": booking.class_event_id,
        "class_name": booking.class_event.title,
        "student_name": booking.student.name,
        "amount": record["amount"],
        "due_date": installment.due_date,
        "days_overdue": (today - installment.due_date).days,
        "last_reminded_on": installment.last_reminded_on,
    }


@api_view(["GET"])
def summary(request):
    host = request.user.host
    zone = _host_timezone(host)
    if zone is None:
        return _error("invalid_timezone", "The host timezone is not valid.", status.HTTP_400_BAD_REQUEST)
    period, error = _period(request, zone)
    if error:
        return error

    payments = _payment_period(
        Payment.objects.filter(booking__class_event__host=host).select_related("booking"),
        period,
        zone,
    )
    payment_totals = payments.aggregate(amount=Sum("amount"), count=Count("pk"))
    unique_students = payments.values("booking__student_id").distinct().count()

    booking_values = Booking.objects.filter(
        class_event__host=host,
        status__in=[Booking.Status.ACTIVE, Booking.Status.PENDING_PAYMENT],
    ).values_list("amount_due", "amount_paid")
    still_to_come = sum((max(due - paid, ZERO) for due, paid in booking_values), ZERO)

    installment_query = Installment.objects.filter(
        booking__class_event__host=host,
        booking__status__in=[Booking.Status.ACTIVE, Booking.Status.PENDING_PAYMENT],
        due_date__lte=period["today"],
    )
    if period["start"]:
        installment_query = installment_query.filter(due_date__gte=period["start"])
    with timezone.override(zone):
        due_total = installment_query.aggregate(amount=Sum("amount"))["amount"] or ZERO
        paid_on_time = installment_query.filter(
            status=Installment.Status.PAID,
            paid_at__isnull=False,
            paid_at__date__lte=F("due_date"),
        ).aggregate(amount=Sum("amount"))["amount"] or ZERO

    overdue_rows = _overdue_installments(host, period["today"])
    overdue_total = sum((row["amount"] for row in overdue_rows), ZERO)
    overdue_booking_count = len({row["booking"].pk for row in overdue_rows})
    paid_on_time_percent = (
        round(float(paid_on_time / due_total * 100), 1) if due_total > ZERO else None
    )

    return Response({
        "range": period["name"],
        "timezone": host.timezone,
        "as_of": period["now"].isoformat(),
        "period_start": period["start"].isoformat() if period["start"] else None,
        "collected_amount": payment_totals["amount"] or ZERO,
        "successful_payment_count": payment_totals["count"] or 0,
        "unique_student_count": unique_students,
        "paid_on_time_percent": paid_on_time_percent,
        "paid_on_time_numerator": paid_on_time,
        "paid_on_time_denominator": due_total,
        "still_to_come_amount": still_to_come,
        "overdue_amount": overdue_total,
        "overdue_booking_count": overdue_booking_count,
    })


@api_view(["GET"])
def monthly_collections(request):
    host = request.user.host
    zone = _host_timezone(host)
    if zone is None:
        return _error("invalid_timezone", "The host timezone is not valid.", status.HTTP_400_BAD_REQUEST)
    now = timezone.now().astimezone(zone)
    first_month_index = now.year * 12 + now.month - 1 - 11
    first_month = date(first_month_index // 12, first_month_index % 12 + 1, 1)
    end_index = now.year * 12 + now.month
    end_date = date(end_index // 12, end_index % 12 + 1, 1)
    start_dt = _local_datetime(first_month, zone)
    end_dt = _local_datetime(end_date, zone)

    grouped = (
        Payment.objects.filter(
            booking__class_event__host=host,
            status=Payment.Status.SUCCESS,
            paid_at__gte=start_dt,
            paid_at__lt=end_dt,
        )
        .annotate(month=TruncMonth("paid_at", tzinfo=zone))
        .values("month")
        .annotate(amount=Sum("amount"), count=Count("pk"))
    )
    by_month = {
        (row["month"].year, row["month"].month): row for row in grouped
    }
    results = []
    for offset in range(12):
        month_index = first_month.year * 12 + first_month.month - 1 + offset
        year, month = month_index // 12, month_index % 12 + 1
        row = by_month.get((year, month), {})
        results.append({
            "month": f"{year:04d}-{month:02d}",
            "amount": row.get("amount") or ZERO,
            "payment_count": row.get("count") or 0,
        })
    return Response({"timezone": host.timezone, "results": results})


@api_view(["GET"])
def class_ranking(request):
    host = request.user.host
    zone = _host_timezone(host)
    if zone is None:
        return _error("invalid_timezone", "The host timezone is not valid.", status.HTTP_400_BAD_REQUEST)
    period, error = _period(request, zone)
    if error:
        return error

    classes = list(
        ClassEvent.objects.filter(host=host).annotate(
            has_future_session=Exists(
                Session.objects.filter(
                    class_event_id=OuterRef("pk"),
                    starts_at__gte=timezone.now(),
                )
            )
        ).values("id", "title", "price", "has_future_session")
    )
    class_ids = [item["id"] for item in classes]
    collected = {}
    for row in _payment_period(
        Payment.objects.filter(booking__class_event_id__in=class_ids),
        period,
        zone,
    ).values("booking__class_event_id").annotate(amount=Sum("amount"), count=Count("pk")):
        collected[row["booking__class_event_id"]] = row

    booking_totals = {}
    for class_id, due, paid, student_id in Booking.objects.filter(
        class_event_id__in=class_ids,
        status__in=[Booking.Status.ACTIVE, Booking.Status.PENDING_PAYMENT],
    ).values_list("class_event_id", "amount_due", "amount_paid", "student_id"):
        totals = booking_totals.setdefault(class_id, {"balance": ZERO, "students": set()})
        totals["balance"] += max(due - paid, ZERO)
        if due > ZERO:
            totals["students"].add(student_id)

    results = []
    for item in classes:
        received = collected.get(item["id"], {})
        totals = booking_totals.get(item["id"], {"balance": ZERO, "students": set()})
        results.append({
            "class_id": item["id"],
            "class_name": item["title"],
            "price": item["price"],
            "collected_amount": received.get("amount") or ZERO,
            "payment_count": received.get("count") or 0,
            "student_count": len(totals["students"]),
            "outstanding_amount": totals["balance"],
            "ended": not item["has_future_session"],
        })
    results.sort(key=lambda item: (-item["collected_amount"], item["class_id"]))
    return Response({"range": period["name"], "results": results})


@api_view(["GET"])
def overdue(request):
    host = request.user.host
    zone = _host_timezone(host)
    if zone is None:
        return _error("invalid_timezone", "The host timezone is not valid.", status.HTTP_400_BAD_REQUEST)
    class_id, error = _validate_class_id(request, host)
    if error:
        return error
    today = timezone.now().astimezone(zone).date()
    rows = [
        _overdue_payload(row, today)
        for row in _overdue_installments(host, today, class_id=class_id)
    ]
    return Response(_page(request, rows))


@api_view(["GET"])
def reminder_preview(request):
    host = request.user.host
    zone = _host_timezone(host)
    if zone is None:
        return _error("invalid_timezone", "The host timezone is not valid.", status.HTTP_400_BAD_REQUEST)
    class_id, error = _validate_class_id(request, host)
    if error:
        return error
    today = timezone.now().astimezone(zone).date()
    rows = _overdue_installments(host, today, class_id=class_id)
    samples = []
    opted_out = 0
    for row in rows:
        booking = row["booking"]
        if booking.student.whatsapp_opt_out:
            opted_out += 1
            continue
        if len(samples) >= 3:
            continue
        installment = row["installment"]
        context = booking_context(booking)
        context.update({
            "installment_amount": templates.money(row["amount"], booking.class_event.currency),
            "due_phrase": phrase_for((today - installment.due_date).days),
        })
        samples.append({
            "student_name": booking.student.name,
            "class_name": booking.class_event.title,
            "message": templates.render("payment_due", host, context),
        })
    host_enabled = templates.is_enabled("payment_due", host)
    template_ready = payment_template_is_configured()
    allowed = host_enabled and template_ready
    disabled_reason = None
    if not host_enabled:
        disabled_reason = "Payment reminders are disabled in your settings."
    elif not template_ready:
        disabled_reason = "An approved WhatsApp payment template is not configured."
    return Response({
        "eligible_count": len(rows) - opted_out if host_enabled else 0,
        "overdue_count": len(rows),
        "opted_out_count": opted_out,
        "send_allowed": allowed,
        "template_name": settings.WHATSAPP_PAYMENT_TEMPLATE_NAME or None,
        "disabled_reason": disabled_reason,
        "samples": samples,
    })


@api_view(["POST"])
def send_overdue_reminders(request):
    host = request.user.host
    if not templates.is_enabled("payment_due", host):
        return _error(
            "reminders_disabled",
            "Payment reminders are disabled in your settings.",
            status.HTTP_409_CONFLICT,
        )
    if not payment_template_is_configured():
        return _error(
            "template_not_approved",
            "Overdue reminders are disabled until an approved WhatsApp payment template is configured.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    zone = _host_timezone(host)
    if zone is None:
        return _error("invalid_timezone", "The host timezone is not valid.", status.HTTP_400_BAD_REQUEST)
    class_id, error = _validate_class_id(request, host)
    if error:
        return error
    today = timezone.now().astimezone(zone).date()
    rows = _overdue_installments(host, today, class_id=class_id)
    queued = 0
    skipped = 0
    with transaction.atomic():
        for row in rows:
            installment = Installment.objects.select_for_update().select_related(
                "booking__student", "booking__class_event__host"
            ).get(pk=row["installment"].pk)
            if installment.booking.student.whatsapp_opt_out:
                skipped += 1
                continue
            if queue_payment_due_reminder(installment):
                queued += 1
            else:
                skipped += 1
        if queued:
            transaction.on_commit(lambda: dispatch_due_reminders.delay())
    return Response({
        "queued": queued,
        "skipped": skipped,
    }, status=status.HTTP_202_ACCEPTED)

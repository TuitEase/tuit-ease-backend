import json
import logging

from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import serializers
from django.conf import settings
from django.db.models import Count, Sum, F, Q
from django.utils import timezone

from bookings.services import paginate_queryset
from bookings.models import Booking
from classes.models import ClassEvent

from . import paystack
from .models import WebhookEvent, Payment, Installment
from .services import apply_successful_payment
from .fees import fee_preview, percent_text

from decimal import Decimal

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
    class Meta:
        model = ClassEvent
        fields = [
            "class_id", "title", "total_students", "is_paid", "price",
            "total_paid", "amount_over_due"
        ]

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


@api_view(['GET'])
def stats(request):
    bookings = Booking.objects.filter(class_event__host=request.user.host)
    booking_ids  = bookings.values_list('id', flat=True)
    payments = Payment.objects.filter(booking__in=booking_ids).aggregate(
        total_paid=Sum(
            "amount",
            filter=Q(status=Payment.Status.SUCCESS)
        )
    )
    installment_stat = bookings.aggregate(
        still_to_come=Sum(
            "installments__amount",
            filter=Q(installments__status=Installment.Status.PENDING, installments__due_date__gt=timezone.localdate())
        ),
        still_to_come_count=Count(
            "installments",
            filter=Q(installments__status=Installment.Status.PENDING, installments__due_date__gt=timezone.localdate())
        ),
        over_due_amount=Sum(
            "installments__amount",
            filter=Q(installments__status=Installment.Status.PENDING, installments__due_date__lt=timezone.localdate())
        ),
        over_due_count=Count(
            "installments",
            filter=Q(installments__status=Installment.Status.PENDING, installments__due_date__lt=timezone.localdate())
        )
    )

    return Response(
        {
            "total_paid": payments['total_paid'],
            "still_to_come": installment_stat['still_to_come'],
            "still_to_come_count": installment_stat['still_to_come_count'],
            "over_due_amount": installment_stat['over_due_amount'],
            "over_due_count": installment_stat['over_due_count']
        }
    )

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
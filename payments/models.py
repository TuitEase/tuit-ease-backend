import uuid
from decimal import Decimal

from django.db import models

from bookings.models import Booking


def new_reference():
    return f"cf_{uuid.uuid4().hex}"


class Installment(models.Model):
    """One scheduled part of a booking's price. A booking paid in full has a single installment."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="installments")
    number = models.PositiveSmallIntegerField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    due_date = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    paid_at = models.DateTimeField(null=True, blank=True)
    reminders_sent = models.PositiveSmallIntegerField(default=0)
    last_reminded_on = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["number"]
        unique_together = [("booking", "number")]


class Payment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"

    class Method(models.TextChoices):
        PAYSTACK = "paystack", "Paystack"
        MANUAL = "manual", "Manual (cash or transfer)"

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="payments")
    installment = models.ForeignKey(Installment, null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    reference = models.CharField(max_length=80, unique=True, default=new_reference)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    # The split frozen at the moment this payment was started. Storing it keeps
    # old receipts truthful when the platform rate or Paystack's fees change.
    platform_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    processing_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    platform_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    method = models.CharField(max_length=10, choices=Method.choices, default=Method.PAYSTACK)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def host_receives(self) -> Decimal:
        return self.amount - self.platform_fee - self.processing_fee


class WebhookEvent(models.Model):
    """Every Paystack webhook we receive. Makes processing idempotent and auditable."""

    key = models.CharField(max_length=160, unique=True)  # event + reference
    event = models.CharField(max_length=80)
    payload = models.JSONField()
    processed = models.BooleanField(default=False)
    received_at = models.DateTimeField(auto_now_add=True)

from django.db import models
from django.db.models import Q

from bookings.models import Booking, Student
from classes.models import Session
from payments.models import Installment


class Reminder(models.Model):
    class Kind(models.TextChoices):
        CONFIRMATION = "confirmation", "Booking confirmation"
        CONFIRM_SEAT = "confirm_seat", "Confirm your seat"
        DAY_BEFORE = "day_before", "One day before"
        HOUR_BEFORE = "hour_before", "One hour before"
        THANK_YOU = "thank_you", "After the class",
        CLASS_ANOUCEMENT = "class_anouncement", "Class Anouncement"
        PAYMENT_DUE = "payment_due", "Payment due"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="reminders", null=True)
    session = models.ForeignKey(Session, null=True, blank=True, on_delete=models.CASCADE, related_name="reminders")
    installment = models.ForeignKey(
        Installment, null=True, blank=True, on_delete=models.CASCADE, related_name="reminders"
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    scheduled_for = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    channel = models.CharField(max_length=10, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    handled_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True, null=True)

    message_body = models.TextField(null=True, blank=True)
    
    class Meta:
        ordering = ["scheduled_for"]
        unique_together = [("booking", "session", "kind")]
        constraints = [
            models.UniqueConstraint(
                fields=["installment", "kind"],
                condition=Q(installment__isnull=False),
                name="one_reminder_per_installment_kind",
            )
        ]

class MessageLog(models.Model):
    class Direction(models.TextChoices):
        OUT = "out", "Outbound"
        IN = "in", "Inbound"

    direction = models.CharField(max_length=3, choices=Direction.choices)
    channel = models.CharField(max_length=10)
    phone = models.CharField(max_length=20, db_index=True)
    student = models.ForeignKey(Student, null=True, blank=True, on_delete=models.SET_NULL, related_name="messages")
    body = models.TextField()
    ok = models.BooleanField(default=True)
    error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

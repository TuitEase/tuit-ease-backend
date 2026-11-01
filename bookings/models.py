import uuid
from decimal import Decimal

from django.db import models
from django.utils import timezone

from classes.models import ClassEvent, Session


class Student(models.Model):
    """A person who books classes. No account needed; identified by phone number."""

    name = models.CharField(max_length=160)
    phone = models.CharField(max_length=20, db_index=True)
    email = models.EmailField(blank=True)
    whatsapp_opt_out = models.BooleanField(default=False)
    consented_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.phone})"


class Booking(models.Model):
    class Status(models.TextChoices):
        PENDING_PAYMENT = "pending_payment", "Pending payment"
        ACTIVE = "active", "Active"
        WAITLISTED = "waitlisted", "Waitlisted"
        CANCELLED = "cancelled", "Cancelled"

    SEAT_HOLDING_STATUSES = ("pending_payment", "active")

    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    class_event = models.ForeignKey(ClassEvent, on_delete=models.CASCADE, related_name="bookings")
    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name="bookings")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING_PAYMENT)
    amount_due = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    confirmed_at = models.DateTimeField(null=True, blank=True, help_text="Student replied YES to confirm their seat")
    waitlist_offered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["class_event", "student"],
                condition=~models.Q(status="cancelled"),
                name="one_live_booking_per_student_per_class",
            )
        ]

    def __str__(self):
        return f"{self.student.name} -> {self.class_event.title}"

    @property
    def balance(self):
        return max(self.amount_due - self.amount_paid, Decimal("0"))

    @property
    def payment_state(self):
        if self.amount_due == 0 or self.amount_paid >= self.amount_due:
            return "paid"
        if self.amount_paid > 0:
            return "part_paid"
        return "unpaid"

    @property
    def session_attendance(self):
        attendances = self.attendance.filter(present=True)
        if not attendances:
            return []
        return [
            {"session_id": attendance.session.pk, "session_number": attendance.session.number, "class_id": self.class_event.pk}
            for attendance in attendances
        ]

class Attendance(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="attendance")
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="attendance")
    present = models.BooleanField(default=False)
    marked_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("booking", "session")]

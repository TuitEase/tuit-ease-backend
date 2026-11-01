from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from hosts.models import Host


class ClassEvent(models.Model):
    """A workshop, class or multi-session programme that students book."""

    class Mode(models.TextChoices):
        ONLINE = "online", "Online"
        OFFLINE = "offline", "Offline"
        HYBRID = "hybrid", "Hybrid"

    host = models.ForeignKey(Host, on_delete=models.CASCADE, related_name="classes")
    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True, blank=True)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    currency = models.CharField(max_length=3, default="NGN")
    capacity = models.PositiveIntegerField(default=30)
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.ONLINE)
    meeting_link = models.URLField(blank=True)
    venue = models.CharField(max_length=255, blank=True)
    venue_map_link = models.URLField(blank=True)
    is_published = models.BooleanField(default=True)
    waitlist_enabled = models.BooleanField(default=True)
    # Where students go after booking: the host's WhatsApp group or channel.
    group_link = models.URLField(blank=True)
    # The TuitEase rate locked in when this class was first published. A later
    # settings change must never reprice a class students have already seen.
    platform_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="TuitEase rate (percent) locked in when the class was first published.",
    )

    allow_installments = models.BooleanField(default=False)
    installment_count = models.PositiveSmallIntegerField(default=2)
    installment_interval_days = models.PositiveSmallIntegerField(default=14)

    require_seat_confirmation = models.BooleanField(
        default=True, help_text="Ask students to reply YES to confirm their seat"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.title)[:200] or "class"
            slug, n = base, 2
            while ClassEvent.objects.filter(slug=slug).exists():
                slug = f"{base}-{n}"
                n += 1
            self.slug = slug
        super().save(*args, **kwargs)

    @property
    def first_session(self):
        return self.sessions.order_by("starts_at").first()

    @property
    def effective_platform_percent(self) -> Decimal:
        """The rate this class pays: its snapshot, or the current setting for old/unpublished rows."""
        if self.platform_percent is not None:
            return self.platform_percent
        return Decimal(str(settings.PLATFORM_FEE_PERCENT))

    @property
    def next_session(self):
        return self.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at").first()

    def seats_taken(self):
        from bookings.models import Booking

        return self.bookings.filter(status__in=Booking.SEAT_HOLDING_STATUSES).count()

    def seats_left(self):
        return max(self.capacity - self.seats_taken(), 0)


class Session(models.Model):
    """One meeting of a class. A one-off workshop has a single session."""

    class_event = models.ForeignKey(ClassEvent, on_delete=models.CASCADE, related_name="sessions")
    number = models.PositiveSmallIntegerField(default=1)
    starts_at = models.DateTimeField()
    duration_minutes = models.PositiveIntegerField(default=120)
    replay_link = models.URLField(blank=True)
    meeting_link = models.URLField(blank=True, null=True)
    venue = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        ordering = ["starts_at"]
        unique_together = [("class_event", "number")]

    def __str__(self):
        return f"{self.class_event.title} #{self.number}"

    @property
    def ends_at(self):
        return self.starts_at + timedelta(minutes=self.duration_minutes)

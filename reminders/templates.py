"""Message wording. Hosts can override or disable any kind via Host.reminder_overrides."""

from zoneinfo import ZoneInfo

from django.conf import settings

DEFAULTS = {
    "confirmation": (
        "Hi {student_name}, your seat for {class_title} is booked. "
        "First session: {date} at {time}. {where}\n"
        "Amount paid so far: {amount_paid} of {amount_due}. Ref: {booking_ref}"
    ),
    "confirm_seat": (
        "Hi {student_name}, {class_title} starts on {date} at {time}. "
        "Reply YES to confirm you're coming so we keep your seat."
    ),
    "day_before": "Reminder: {class_title} is tomorrow, {date} at {time}. {where}",
    "hour_before": "{class_title} starts in about an hour ({time}). {where}",
    "thank_you": (
        "Thanks for joining {class_title}, {student_name}! {followup}"
    ),
    "waitlist_offer": (
        "Good news {student_name}! A seat opened up for {class_title}. "
        "Complete your booking here to keep it: {pay_link}"
    ),
    "waitlist_joined": (
        "Hi {student_name}, {class_title} is full right now, so you're on the waiting list. "
        "We'll message you the moment a seat opens."
    ),
    "payment_due": (
        "Hi {student_name}, your payment of {installment_amount} for {class_title} is due {due_phrase}. "
        "Pay securely here: {pay_link}"
    ),
    "seat_released": (
        "Hi {student_name}, we couldn't confirm your seat for {class_title}, so it has been "
        "offered to the next person. Reply here if you still want to join."
    ),
    "booking_expired": (
        "Hi {student_name}, your booking for {class_title} wasn't completed in time, so the seat was released. "
        "You can book again any time: {class_link}"
    ),
    "class_anouncement": (
        "Hi {student_name}, here's an update about {class_title}: \n{followup} \n\n{host_name}"
    )
}


def money(amount, currency="NGN"):
    symbol = {"NGN": "₦"}.get(currency, currency + " ")
    return f"{symbol}{amount:,.0f}"


def where_text(class_event, session=None):
    parts = []
    if class_event.mode in ("online", "hybrid") and class_event.meeting_link:
        parts.append(f"Join online: {class_event.meeting_link}")
    if class_event.mode in ("offline", "hybrid") and class_event.venue:
        venue = f"Venue: {class_event.venue}"
        if class_event.venue_map_link:
            venue += f" ({class_event.venue_map_link})"
        parts.append(venue)
    if class_event.group_link:
        parts.append(f"Class group: {class_event.group_link}")
    return " ".join(parts)


def local_dt(dt, host):
    return dt.astimezone(ZoneInfo(host.timezone or settings.TIME_ZONE))


def is_enabled(kind, host):
    overrides = getattr(host, "reminder_overrides", {})
    override = overrides.get(kind) if isinstance(overrides, dict) else None
    return not isinstance(override, dict) or override.get("enabled", True) is not False


def render(kind, host, context):
    """Return the message body, or None when the host disabled this kind."""
    if not is_enabled(kind, host):
        return None
    template = DEFAULTS[kind]
    overrides = getattr(host, "reminder_overrides", {})
    override = overrides.get(kind) if isinstance(overrides, dict) else None
    if (
        kind != "payment_due"
        and isinstance(override, dict)
        and isinstance(override.get("template"), str)
        and override["template"].strip()
    ):
        template = override["template"]

    class _Safe(dict):
        def __missing__(self, key):
            return ""

    return template.format_map(_Safe(context)).strip()


from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from django.conf import settings

PAYSTACK_PERCENT = Decimal("0.015")
PAYSTACK_FLAT = Decimal("100")
PAYSTACK_FLAT_WAIVED_BELOW = Decimal("2500")
PAYSTACK_CAP = Decimal("2000")
KOBO = Decimal("0.01")


@dataclass(frozen=True)
class Breakdown:
    student_pays: Decimal
    platform_fee: Decimal
    processing_fee: Decimal
    host_receives: Decimal


def paystack_fee(amount) -> Decimal:
    amount = Decimal(amount)
    fee = amount * PAYSTACK_PERCENT
    if amount >= PAYSTACK_FLAT_WAIVED_BELOW:
        fee += PAYSTACK_FLAT
    return min(fee, PAYSTACK_CAP).quantize(KOBO, rounding=ROUND_CEILING)


def normalize_percent(percent=None) -> Decimal:
    """The TuitEase rate as a percentage.

    Published classes pass their own snapshot; everything else falls back to the
    current setting. Keeping this in one place means a preview, a payment and a
    published class can never disagree about which rate applies.
    """
    raw = settings.PLATFORM_FEE_PERCENT if percent is None else percent
    return Decimal(str(raw)).quantize(Decimal("0.01"))


def percent_text(percent=None) -> str:
    """The rate as a display string: `4`, `2.5`, `0` — never `4.00` or `1E+1`."""
    text = format(normalize_percent(percent), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def platform_fee(amount, percent=None) -> Decimal:
    rate = normalize_percent(percent)
    return (Decimal(amount) * rate / 100).quantize(KOBO, rounding=ROUND_HALF_UP)


def breakdown(amount, percent=None) -> Breakdown:
    """What a payment of `amount` leaves the host. Raises ValueError if nothing would be left."""
    amount = Decimal(amount).quantize(KOBO)
    ours = platform_fee(amount, percent)
    processing = paystack_fee(amount)
    host = amount - ours - processing
    if amount <= 0 or host <= 0:
        raise ValueError("Payment is too small to cover fees")
    return Breakdown(student_pays=amount, platform_fee=ours, processing_fee=processing, host_receives=host)


def fee_preview(amount, percent=None) -> dict:
    """Numbers for the host's "You receive" panel: what a student pays and what the host keeps.

    Amounts are naira strings (e.g. "48000.00"). `percent` is the class snapshot
    when there is one; otherwise the current setting is used.
    Raises ValueError for an amount that is not a positive number or is too small to cover fees.
    """
    try:
        b = breakdown(amount, percent)
    except ArithmeticError as exc:  # Decimal raises InvalidOperation for non-numbers
        raise ValueError("Amount must be a number") from exc
    return {
        "student_pays": str(b.student_pays),
        "platform_fee": str(b.platform_fee),
        "processing_fee": str(b.processing_fee),
        "host_receives": str(b.host_receives),
        "platform_percent": percent_text(percent),
    }
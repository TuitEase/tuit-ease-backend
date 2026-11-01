import re

from django.conf import settings


def normalize_phone(raw: str) -> str:
    """Return digits only in international form (e.g. 08012345678 -> 2348012345678).

    Raises ValueError when the number is clearly invalid.
    """
    digits = re.sub(r"\D", "", raw or "")
    cc = settings.DEFAULT_COUNTRY_CALLING_CODE
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = cc + digits[1:]
    elif len(digits) == 10:  # national number without the leading zero
        digits = cc + digits
    if not 10 <= len(digits) <= 15:
        raise ValueError("Enter a valid phone number")
    return digits

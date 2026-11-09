"""Outbound messaging: WhatsApp first, SMS as a fallback.

Providers are selected by settings (WHATSAPP_PROVIDER / SMS_PROVIDER):
  * "console": logs the message and reports success (development and tests)
  * "cloud" (WhatsApp) / "termii" (SMS): real delivery

Note: the WhatsApp Business Platform only allows business-initiated messages that use
pre-approved templates. Production sends should use approved templates whose wording matches
reminders.templates.DEFAULTS; free-form text works inside the 24-hour customer-service window.
"""

import logging
from dataclasses import dataclass

import requests
from django.conf import settings

from .models import MessageLog

logger = logging.getLogger(__name__)


@dataclass
class SendResult:
    ok: bool
    channel: str = ""
    skipped: bool = False
    error: str = ""


def payment_template_is_configured() -> bool:
    return bool(
        getattr(settings, "WHATSAPP_PAYMENT_TEMPLATE_APPROVED", False)
        and getattr(settings, "WHATSAPP_PAYMENT_TEMPLATE_NAME", "").strip()
    )


def _send_whatsapp(phone: str, body: str) -> None:
    provider = settings.WHATSAPP_PROVIDER
    if provider == "console":
        logger.info("[whatsapp -> %s] %s", phone, body)
        return
    if provider == "cloud":
        url = f"https://graph.facebook.com/v20.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {settings.WHATSAPP_API_TOKEN}"},
            json={"messaging_product": "whatsapp", "to": phone, "type": "text", "text": {"body": body}},
            timeout=15,
        )
        resp.raise_for_status()
        return
    raise RuntimeError(f"Unknown WHATSAPP_PROVIDER: {provider}")


def _send_sms(phone: str, body: str) -> None:
    provider = settings.SMS_PROVIDER
    if provider == "console":
        logger.info("[sms -> %s] %s", phone, body)
        return
    if provider == "termii":
        resp = requests.post(
            "https://api.ng.termii.com/api/sms/send",
            json={
                "api_key": settings.SMS_API_KEY,
                "to": phone,
                "from": settings.SMS_SENDER_ID,
                "sms": body,
                "type": "plain",
                "channel": "generic",
            },
            timeout=15,
        )
        resp.raise_for_status()
        return
    raise RuntimeError(f"Unknown SMS_PROVIDER: {provider}")


def send_message(phone: str, body: str, student=None, respect_opt_out: bool = True) -> SendResult:
    """Send via WhatsApp, falling back to SMS. Every attempt is logged."""
    if respect_opt_out and student is not None and student.whatsapp_opt_out:
        return SendResult(ok=False, skipped=True, error="student opted out")

    errors = []
    for channel, sender in (("whatsapp", _send_whatsapp), ("sms", _send_sms)):
        try:
            sender(phone, body)
        except Exception as exc:  # provider errors must never crash the task loop
            errors.append(f"{channel}: {exc}")
            logger.warning("Send via %s failed for %s: %s", channel, phone, exc)
            MessageLog.objects.create(
                direction="out", channel=channel, phone=phone, student=student, body=body, ok=False, error=str(exc)[:255]
            )
            continue
        MessageLog.objects.create(direction="out", channel=channel, phone=phone, student=student, body=body, ok=True)
        return SendResult(ok=True, channel=channel)
    return SendResult(ok=False, error="; ".join(errors)[:255])


def send_approved_template(
    phone: str,
    template_name: str,
    language: str,
    parameters: list[str],
    body: str,
    student=None,
) -> SendResult:
    """Send an approved WhatsApp template; never substitute free-form WhatsApp text."""
    if student is not None and student.whatsapp_opt_out:
        return SendResult(ok=False, skipped=True, error="student opted out")

    if not payment_template_is_configured():
        return SendResult(ok=False, skipped=True, error="payment template is not approved")

    try:
        if settings.WHATSAPP_PROVIDER == "console":
            logger.info("[whatsapp template %s -> %s] %s", template_name, phone, body)
        elif settings.WHATSAPP_PROVIDER == "cloud":
            url = f"https://graph.facebook.com/v20.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
            response = requests.post(
                url,
                headers={"Authorization": f"Bearer {settings.WHATSAPP_API_TOKEN}"},
                json={
                    "messaging_product": "whatsapp",
                    "to": phone,
                    "type": "template",
                    "template": {
                        "name": template_name,
                        "language": {"code": language},
                        "components": [{
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": value} for value in parameters
                            ],
                        }],
                    },
                },
                timeout=15,
            )
            response.raise_for_status()
        else:
            raise RuntimeError(f"Unknown WHATSAPP_PROVIDER: {settings.WHATSAPP_PROVIDER}")
    except Exception as exc:
        logger.warning("Approved WhatsApp template send failed for %s: %s", phone, exc)
        MessageLog.objects.create(
            direction="out",
            channel="whatsapp",
            phone=phone,
            student=student,
            body=body,
            ok=False,
            error=str(exc)[:255],
        )
        return SendResult(ok=False, channel="whatsapp", error=str(exc)[:255])

    MessageLog.objects.create(
        direction="out",
        channel="whatsapp",
        phone=phone,
        student=student,
        body=body,
        ok=True,
    )
    return SendResult(ok=True, channel="whatsapp")

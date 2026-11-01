import hashlib
import hmac
import logging
import secrets
from datetime import timedelta
from smtplib import SMTPException

import requests
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from payments import paystack

from .models import Host, PasswordResetOTP
from .utils import normalize_phone

User = get_user_model()
logger = logging.getLogger(__name__)


class AuthThrottle(ScopedRateThrottle):
    scope = "auth"


class HostSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email", required=False)
    payout_ready = serializers.BooleanField(read_only=True)
    payout_bank_code = serializers.CharField(read_only=True)
    payout_account_last4 = serializers.CharField(read_only=True)
    needs_onboarding = serializers.SerializerMethodField()
    total_message_per_day = serializers.IntegerField(default=settings.MESSAGE_CAP_PER_DAY, read_only=True)

    class Meta:
        model = Host
        fields = [
            "id", "email", "business_name", "whatsapp_number", "host_type", "timezone", "summary_hour",
            "daily_summary_enabled", "reminder_overrides", "payout_ready", "payout_bank_code",
            "payout_account_last4", "needs_onboarding", "total_message_per_day"
        ]
        read_only_fields = ["id"]

    def validate_email(self, value):
        email = value.strip().lower()
        users = User.objects.filter(username=email).exclude(pk=self.instance.user_id if self.instance else None)
        if users.exists():
            raise serializers.ValidationError("An account with this email already exists.")
        return email

    def get_needs_onboarding(self, obj):
        return obj.onboarded_at is None

    def update(self, instance, validated_data):
        user_data = validated_data.pop("user", {})
        email = user_data.get("email")
        if email:
            instance.user.email = email
            instance.user.username = email
            instance.user.save(update_fields=["email", "username"])
        return super().update(instance, validated_data)

    def validate_whatsapp_number(self, value):
        if not value:
            return ""
        try:
            return normalize_phone(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc


class RegisterSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=160)
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)
    whatsapp_number = serializers.CharField(required=False, allow_blank=True, default="")
    accepted_terms = serializers.BooleanField()

    def validate_email(self, value):
        value = value.lower()
        if User.objects.filter(username=value).exists():
            raise serializers.ValidationError("That email is already registered. Sign in instead?")
        return value

    def validate_accepted_terms(self, value):
        if not value:
            raise serializers.ValidationError("Please accept the Terms and Privacy Policy.")
        return value

    def validate_whatsapp_number(self, value):
        if not value:
            return ""
        try:
            return normalize_phone(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate(self, attrs):
        try:
            validate_password(attrs["password"])
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"password": list(exc.messages)}) from exc
        return attrs


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.strip().lower()


class PasswordResetConfirmSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.RegexField(r"^\d{6}$")
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_email(self, value):
        return value.strip().lower()


PASSWORD_RESET_REQUEST_MESSAGE = "If an account exists for that email, a verification code has been sent."
PASSWORD_RESET_INVALID_MESSAGE = "That verification code is invalid or has expired. Request a new code and try again."
PASSWORD_RESET_TTL = timedelta(minutes=10)
PASSWORD_RESET_RESEND_DELAY = timedelta(minutes=1)
PASSWORD_RESET_MAX_ATTEMPTS = 5


def _password_reset_digest(user_id, code):
    message = f"{user_id}:{code}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def request_password_reset(request):
    serializer = PasswordResetRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    user = None
    code = None
    code_digest = None
    with transaction.atomic():
        user = User.objects.select_for_update().filter(
            email__iexact=serializer.validated_data["email"], host__isnull=False
        ).first()
        if user is not None:
            now = timezone.now()
            reset_record = PasswordResetOTP.objects.filter(user=user).first()
            if reset_record is None or now - reset_record.created_at >= PASSWORD_RESET_RESEND_DELAY:
                code = f"{secrets.randbelow(1_000_000):06d}"
                code_digest = _password_reset_digest(user.pk, code)
                PasswordResetOTP.objects.update_or_create(
                    user=user,
                    defaults={
                        "code_digest": code_digest,
                        "expires_at": now + PASSWORD_RESET_TTL,
                        "attempts": 0,
                    },
                )

    if user is not None and code is not None and code_digest is not None:
        try:
            sent = send_mail(
                subject="Your TuitEase password reset code",
                message=(
                    f"Your TuitEase verification code is {code}.\n\n"
                    "It expires in 10 minutes. If you did not request a password reset, "
                    "you can ignore this email."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False,
            )
            if sent != 1:
                logger.error("Password reset email was not accepted for user id %s", user.pk)
                PasswordResetOTP.objects.filter(user=user, code_digest=code_digest).delete()
        except (OSError, SMTPException):
            logger.exception("Could not send password reset email for user id %s", user.pk)
            PasswordResetOTP.objects.filter(user=user, code_digest=code_digest).delete()

    return Response({"detail": PASSWORD_RESET_REQUEST_MESSAGE}, status=status.HTTP_202_ACCEPTED)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def confirm_password_reset(request):
    serializer = PasswordResetConfirmSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    user = User.objects.filter(email__iexact=data["email"], host__isnull=False).first()
    if user is None:
        return Response({"detail": PASSWORD_RESET_INVALID_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        try:
            reset_record = PasswordResetOTP.objects.select_for_update().get(user=user)
        except PasswordResetOTP.DoesNotExist:
            return Response({"detail": PASSWORD_RESET_INVALID_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        if reset_record.expires_at <= now or reset_record.attempts >= PASSWORD_RESET_MAX_ATTEMPTS:
            reset_record.delete()
            return Response({"detail": PASSWORD_RESET_INVALID_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)

        supplied_digest = _password_reset_digest(user.pk, data["code"])
        if not hmac.compare_digest(reset_record.code_digest, supplied_digest):
            reset_record.attempts += 1
            if reset_record.attempts >= PASSWORD_RESET_MAX_ATTEMPTS:
                reset_record.delete()
            else:
                reset_record.save(update_fields=["attempts"])
            return Response({"detail": PASSWORD_RESET_INVALID_MESSAGE}, status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(data["password"], user=user)
        except DjangoValidationError as exc:
            return Response({"password": list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(data["password"])
        user.save(update_fields=["password"])
        Token.objects.filter(user=user).delete()
        reset_record.delete()
    return Response({"detail": "Your password has been reset. Sign in with your new password."})


def _session_payload(user):
    token, _ = Token.objects.get_or_create(user=user)
    return {"token": token.key, "host": HostSerializer(user.host).data}


def _create_host_user(email, name, password=None, whatsapp=""):
    with transaction.atomic():
        user = User.objects.create_user(username=email, email=email, first_name=name[:150])
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save()
        Host.objects.create(user=user, business_name=name, whatsapp_number=whatsapp)
    return user


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def register(request):
    ser = RegisterSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    d = ser.validated_data
    user = _create_host_user(d["email"], d["name"], d["password"], d["whatsapp_number"])
    return Response(_session_payload(user), status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def login(request):
    email = (request.data.get("email") or "").lower()
    user = authenticate(username=email, password=request.data.get("password") or "")
    if user is None or not hasattr(user, "host"):
        return Response({"detail": "Wrong email or password."}, status=status.HTTP_400_BAD_REQUEST)
    return Response(_session_payload(user))


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([AuthThrottle])
def google_login(request):
    """Sign in or sign up with a Google ID token from Google Identity Services."""
    id_token = request.data.get("id_token") or ""
    if not id_token or not settings.GOOGLE_CLIENT_ID:
        return Response({"detail": "Google sign-in is not available."}, status=status.HTTP_400_BAD_REQUEST)
    try:
        resp = requests.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}, timeout=10)
        info = resp.json()
    except (requests.RequestException, ValueError):
        return Response({"detail": "Could not verify Google sign-in."}, status=status.HTTP_400_BAD_REQUEST)
    if (
        not resp.ok
        or info.get("aud") != settings.GOOGLE_CLIENT_ID
        or str(info.get("email_verified")).lower() != "true"
        or not info.get("email")
    ):
        return Response({"detail": "Google sign-in failed."}, status=status.HTTP_400_BAD_REQUEST)

    email = info["email"].lower()
    user = User.objects.filter(username=email).first()
    created = False
    if user is None:
        user = _create_host_user(email, info.get("name") or email.split("@")[0])
        created = True
    elif not hasattr(user, "host"):
        return Response({"detail": "Google sign-in failed."}, status=status.HTTP_400_BAD_REQUEST)
    payload = _session_payload(user)
    payload["created"] = created
    return Response(payload, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(["GET", "PATCH"])
def me(request):
    host = request.user.host
    if request.method == "PATCH":
        ser = HostSerializer(host, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
    return Response(HostSerializer(host).data)


@api_view(["POST"])
def complete_onboarding(request):
    host = request.user.host
    name = (request.data.get("business_name") or "").strip()
    if not name:
        return Response({"business_name": ["Tell us your business or host name."]}, status=status.HTTP_400_BAD_REQUEST)
    host.business_name = name
    host.host_type = (request.data.get("host_type") or "")[:30]
    if request.data.get("whatsapp_number"):
        try:
            host.whatsapp_number = normalize_phone(request.data["whatsapp_number"])
        except ValueError as exc:
            return Response({"whatsapp_number": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
    host.onboarded_at = timezone.now()
    host.save()
    return Response(HostSerializer(host).data)


@api_view(["POST"])
def set_payout(request):
    """Create or update the host's Paystack subaccount without storing full account details."""
    host = request.user.host
    bank_code = str(request.data.get("bank_code") or "").strip()
    account_number = str(request.data.get("account_number") or "").strip()
    if not bank_code or not (account_number.isdigit() and len(account_number) == 10):
        return Response({"detail": "Enter a valid bank and 10-digit account number."}, status=status.HTTP_400_BAD_REQUEST)
    try:
        account_name = paystack.resolve_account_name(account_number=account_number, bank_code=bank_code)
        # The platform cut is sent per payment as `transaction_charge` (from the
        # class's frozen rate), so the subaccount default must not take a cut of
        # its own. Keeping it at 0 makes the per-payment amount authoritative.
        if host.paystack_subaccount_code:
            code = paystack.update_subaccount(
                subaccount_code=host.paystack_subaccount_code,
                business_name=host.business_name,
                bank_code=bank_code,
                account_number=account_number,
                percentage_charge="0",
            )
        else:
            code = paystack.create_subaccount(
                business_name=host.business_name,
                bank_code=bank_code,
                account_number=account_number,
                percentage_charge="0",
            )
    except paystack.PaystackError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    host.paystack_subaccount_code = code
    host.payout_bank_code = bank_code
    host.payout_account_last4 = account_number[-4:]
    host.save(update_fields=["paystack_subaccount_code", "payout_bank_code", "payout_account_last4"])
    payload = HostSerializer(host).data
    payload["account_name"] = account_name
    return Response(payload)

@api_view(["POST"])
def resolve_account(request):
    """Resolve a bank account name from Paystack before the host confirms payout details."""
    bank_code = str(request.data.get("bank_code") or "").strip()
    account_number = str(request.data.get("account_number") or "").strip()
    if not bank_code or not (account_number.isdigit() and len(account_number) == 10):
        return Response({"detail": "Enter a valid bank and 10-digit account number."}, status=status.HTTP_400_BAD_REQUEST)
    try:
        account_name = paystack.resolve_account_name(account_number=account_number, bank_code=bank_code)
    except paystack.PaystackError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"account_name": account_name})


@api_view(["GET"])
def payout_banks(request):
    """Return active Nigerian banks from Paystack without exposing provider credentials."""
    try:
        banks = paystack.list_banks()
    except paystack.PaystackError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    return Response({"banks": banks})

from django.conf import settings
from django.db import models


class Host(models.Model):
    """A person or business that runs workshops and classes."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="host")
    business_name = models.CharField(max_length=160)
    whatsapp_number = models.CharField(
        max_length=20, blank=True, help_text="Digits in international form, e.g. 2348012345678. Optional."
    )
    host_type = models.CharField(max_length=30, blank=True)
    onboarded_at = models.DateTimeField(null=True, blank=True)
    timezone = models.CharField(max_length=64, default="Africa/Lagos")
    summary_hour = models.PositiveSmallIntegerField(default=7, help_text="Local hour for the daily summary (0-23)")
    daily_summary_enabled = models.BooleanField(default=True)
    last_summary_date = models.DateField(null=True, blank=True)
    paystack_subaccount_code = models.CharField(max_length=64, blank=True)
    payout_bank_code = models.CharField(max_length=16, blank=True)
    payout_account_last4 = models.CharField(max_length=4, blank=True)
    # Per-kind overrides: {"day_before": {"enabled": true, "template": "Hi {student_name}..."}}
    reminder_overrides = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    suspended = models.BooleanField(default=False)

    
    def __str__(self):
        return self.business_name

    @property
    def payout_ready(self):
        return bool(self.paystack_subaccount_code)


class PasswordResetOTP(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="password_reset_otp"
    )
    code_digest = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)

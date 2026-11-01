from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bookings.models import Booking
from bookings.services import activate_booking

from . import paystack
from .fees import breakdown
from .models import Installment, Payment


class PaymentError(Exception):
    """Safe-to-show message about why a payment can't be started."""


def next_installment(booking):
    return booking.installments.filter(status=Installment.Status.PENDING).order_by("number").first()


def initialize_payment(booking: Booking, installment: Installment | None = None):
    """Start a Paystack payment for the next unpaid installment. Returns (payment, authorization_url)."""
    if booking.status not in (Booking.Status.PENDING_PAYMENT, Booking.Status.ACTIVE):
        raise PaymentError("This booking is not open for payment.")
    installment = installment or next_installment(booking)
    if installment is None:
        raise PaymentError("Nothing left to pay on this booking.")

    # Reuse an unfinished attempt for the same installment instead of piling up payments.
    percent = booking.class_event.effective_platform_percent
    try:
        quote = breakdown(installment.amount, percent)
    except ValueError as exc:
        raise PaymentError(str(exc)) from exc
    payment = Payment.objects.create(
        booking=booking,
        installment=installment,
        amount=installment.amount,
        platform_fee=quote.platform_fee,
        processing_fee=quote.processing_fee,
        platform_percent=percent,
    )
    email = booking.student.email or f"{booking.student.phone}@students.tuitease.app"
    try:
        data = paystack.initialize_transaction(
            email=email,
            amount=payment.amount,
            reference=payment.reference,
            callback_url=f"{settings.PAYSTACK_CALLBACK_URL}?booking={booking.reference}",
            metadata={"booking": str(booking.reference), "installment": installment.number},
            subaccount=booking.class_event.host.paystack_subaccount_code or None,
            # TuitEase's cut for this exact payment, in kobo. Passing it per
            # transaction means the class snapshot wins over the subaccount's
            # default and a settings change cannot reprice a published class.
            transaction_charge=paystack.to_kobo(quote.platform_fee),
        )
    except paystack.PaystackError as exc:
        payment.status = Payment.Status.FAILED
        payment.save(update_fields=["status"])
        raise PaymentError(str(exc)) from exc
    return payment, data["authorization_url"]


@transaction.atomic
def apply_successful_payment(reference: str, amount_kobo: int | None = None):
    """Mark a payment successful. Idempotent: repeated webhooks and verify calls change nothing.

    Returns the Payment, or None when the reference is unknown or the amount does not match.
    """
    try:
        payment = Payment.objects.select_for_update().select_related("booking").get(reference=reference)
    except Payment.DoesNotExist:
        return None
    if payment.status == Payment.Status.SUCCESS:
        return payment
    if amount_kobo is not None and amount_kobo != paystack.to_kobo(payment.amount):
        return None  # never credit an amount we did not ask for

    payment.status = Payment.Status.SUCCESS
    payment.paid_at = timezone.now()
    payment.save(update_fields=["status", "paid_at"])
    _credit_booking(payment)
    return payment


def _credit_booking(payment: Payment):
    booking = Booking.objects.select_for_update().get(pk=payment.booking_id)
    booking.amount_paid = (booking.amount_paid + payment.amount).quantize(Decimal("0.01"))
    booking.save(update_fields=["amount_paid"])
    if payment.installment_id:
        Installment.objects.filter(pk=payment.installment_id).update(
            status=Installment.Status.PAID, paid_at=timezone.now()
        )
    if booking.status == Booking.Status.PENDING_PAYMENT:
        activate_booking(booking)


@transaction.atomic
def record_manual_payment(booking: Booking, amount: Decimal, installment: Installment | None = None):
    """Host records cash or a bank transfer they received directly."""
    amount = Decimal(amount)
    if amount <= 0:
        raise PaymentError("Amount must be greater than zero.")
    if amount > booking.balance:
        raise PaymentError("That is more than the remaining balance.")
    if installment is None:
        installment = next_installment(booking)
        if installment is not None and installment.amount != amount:
            installment = None  # partial or custom amount: credit the booking, leave installments alone
    payment = Payment.objects.create(
        booking=booking,
        installment=installment,
        amount=amount,
        method=Payment.Method.MANUAL,
        status=Payment.Status.SUCCESS,
        paid_at=timezone.now(),
    )
    _credit_booking(payment)
    # Settle any installments now fully covered by the running total.
    booking.refresh_from_db()
    covered = booking.amount_paid
    running = Decimal("0")
    for inst in booking.installments.order_by("number"):
        running += inst.amount
        if covered >= running and inst.status != Installment.Status.PAID:
            inst.status = Installment.Status.PAID
            inst.paid_at = timezone.now()
            inst.save(update_fields=["status", "paid_at"])
    return payment
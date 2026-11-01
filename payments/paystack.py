"""Thin client for the Paystack API."""

import hashlib
import hmac
from decimal import Decimal

import requests
from django.conf import settings


class PaystackError(Exception):
    pass


def to_kobo(amount: Decimal) -> int:
    return int((Decimal(amount) * 100).to_integral_value())


def _headers():
    return {"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}


def initialize_transaction(
    *, email, amount, reference, callback_url, metadata=None, subaccount=None, transaction_charge=None
):
    """Start a Paystack payment.

    When a host subaccount is used, `bearer="subaccount"` makes the host carry
    Paystack's processing fee (the plan: TuitEase pays Paystack nothing), and
    `transaction_charge` (kobo) fixes TuitEase's exact cut for this payment so
    the class's frozen rate wins over the subaccount's default percentage.
    """
    payload = {
        "email": email,
        "amount": to_kobo(amount),
        "reference": reference,
        "callback_url": callback_url,
        "metadata": metadata or {},
    }
    if subaccount:
        payload["subaccount"] = subaccount
        payload["bearer"] = "subaccount"
    if transaction_charge is not None:
        payload["transaction_charge"] = int(transaction_charge)
    try:
        print(f'Payload: {payload}')
        resp = requests.post(f"{settings.PAYSTACK_BASE_URL}/transaction/initialize", json=payload, headers=_headers(), timeout=20)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackError("Could not reach the payment provider. Please try again.") from exc
    if not resp.ok or not data.get("status"):
        raise PaystackError(data.get("message", "Payment could not be started."))
    return data["data"]  # authorization_url, access_code, reference


def verify_transaction(reference):
    try:
        resp = requests.get(f"{settings.PAYSTACK_BASE_URL}/transaction/verify/{reference}", headers=_headers(), timeout=20)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackError("Could not verify the payment right now.") from exc
    if not resp.ok or not data.get("status"):
        raise PaystackError(data.get("message", "Verification failed."))
    print(f"Response Data: {data}")
    return data["data"]  # status, amount (kobo), reference ...


def create_subaccount(*, business_name, bank_code, account_number, percentage_charge):
    """Create a settlement subaccount so a host's share is paid straight to their bank."""
    payload = {
        "business_name": business_name,
        "settlement_bank": bank_code,
        "account_number": account_number,
        "percentage_charge": float(percentage_charge),
    }
    try:
        resp = requests.post(f"{settings.PAYSTACK_BASE_URL}/subaccount", json=payload, headers=_headers(), timeout=20)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackError("Could not reach the payment provider. Please try again.") from exc
    if not resp.ok or not data.get("status"):
        raise PaystackError(data.get("message", "Could not set up your payout account."))
    return data["data"]["subaccount_code"]


def update_subaccount(*, subaccount_code, business_name, bank_code, account_number, percentage_charge):
    """Update settlement details for an existing host subaccount."""
    payload = {
        "business_name": business_name,
        "settlement_bank": bank_code,
        "account_number": account_number,
        "percentage_charge": float(percentage_charge),
    }
    try:
        resp = requests.put(
            f"{settings.PAYSTACK_BASE_URL}/subaccount/{subaccount_code}",
            json=payload,
            headers=_headers(),
            timeout=20,
        )
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackError("Could not reach the payment provider. Please try again.") from exc
    if not resp.ok or not data.get("status"):
        raise PaystackError(data.get("message", "Could not update your payout account."))
    return data.get("data", {}).get("subaccount_code", subaccount_code)


def list_banks(*, country="nigeria", currency="NGN"):
    """Fetch banks server-side so the secret key is never exposed to the frontend."""
    try:
        resp = requests.get(
            f"{settings.PAYSTACK_BASE_URL}/bank",
            params={"country": country, "currency": currency, "perPage": 300},
            headers=_headers(),
            timeout=20,
        )
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackError("Could not retrieve the bank list right now. Please try again.") from exc
    if not isinstance(data, dict):
        raise PaystackError("Could not retrieve the bank list right now.")
    if not resp.ok or not data.get("status") or not isinstance(data.get("data"), list):
        raise PaystackError(data.get("message", "Could not retrieve the bank list right now."))

    banks = []
    for bank in data["data"]:
        if not isinstance(bank, dict):
            continue
        name = bank.get("name")
        code = bank.get("code")
        if bank.get("active") and isinstance(name, str) and name and isinstance(code, (str, int)):
            banks.append({"name": name, "code": str(code)})
    return banks


def resolve_account_name(*, account_number, bank_code):
    """Resolve a bank account number against Paystack so users can verify before submitting."""
    if not bank_code or not str(account_number).isdigit() or len(str(account_number)) != 10:
        raise PaystackError("Enter a valid 10-digit account number and select a bank.")
    try:
        if settings.DEBUG:
            bank_code = "001"
        resp = requests.get(
            f"{settings.PAYSTACK_BASE_URL}/bank/resolve",
            params={"account_number": str(account_number), "bank_code": str(bank_code)},
            headers=_headers(),
            timeout=20,
        )
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise PaystackError("Could not verify this account number right now. Please try again.") from exc
    if not isinstance(data, dict):
        raise PaystackError("Could not verify this account number right now.")
    if not resp.ok or not data.get("status"):
        raise PaystackError(data.get("message", "Could not verify this account number."))

    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    account_name = payload.get("account_name")
    if not isinstance(account_name, str) or not account_name.strip():
        raise PaystackError("We could not confirm the account holder name. Please check the bank details.")
    return account_name.strip()


def valid_signature(raw_body: bytes, signature: str) -> bool:
    """Paystack signs webhooks with HMAC-SHA512 of the raw body using your secret key."""
    if not signature or not settings.PAYSTACK_SECRET_KEY:
        return False
    expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


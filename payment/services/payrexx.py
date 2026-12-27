"""
Payrexx payment service.

Handles gateway creation (hosted checkout) and webhook signature verification.

Auth: Payrexx recommends X-API-KEY header authentication (pass API secret directly).
"""

import hashlib
import hmac
import logging
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import requests
from django.conf import settings

log = logging.getLogger(__name__)

PAYREXX_API_BASE = "https://api.payrexx.com/v1.16"
GATEWAY_VALIDITY_MINUTES = 30
# Payrexx can only refund TWINT amounts in steps of 5 centimes
TWINT_STEP = Decimal("0.05")


def gross_up(net: Decimal, fee_rate: Decimal, fee_flat: Decimal) -> Decimal:
    """
    Return the amount to charge the user so the school receives exactly `net`
    after Payrexx deducts its percentage fee and flat fee.

    Formula: gross = (net + flat) / (1 - rate), rounded up to the nearest centime.
    """
    return ((net + fee_flat) / (1 - fee_rate)).quantize(Decimal("0.01"), ROUND_UP)


def _fee_config(method: str) -> tuple[Decimal, Decimal]:
    cfg = settings.PAYREXX
    if method == "twint":
        return cfg["twint_fee_rate"], cfg["twint_fee_flat"]
    return cfg["card_fee_rate"], cfg["card_fee_flat"]


def net_from_gross(gross: Decimal, method: str) -> Decimal:
    """Inverse of gross_up: the amount credited for a charge of `gross`."""
    fee_rate, fee_flat = _fee_config(method)
    net = gross * (1 - fee_rate) - fee_flat
    return max(Decimal(0), net.quantize(Decimal("0.01"), ROUND_DOWN))


def charge_for(net: Decimal, method: str) -> Decimal:
    """The amount to charge so that at least `net` can be credited."""
    gross = gross_up(net, *_fee_config(method))
    if method == "twint":
        gross = (gross / TWINT_STEP).to_integral_value(ROUND_UP) * TWINT_STEP
    return gross


def _payment_methods(method: str) -> list[str]:
    if method == "twint":
        return ["twint"]
    return ["visa", "mastercard", "apple-pay", "google-pay", "samsung-pay"]


def compute_gross(subscription, method: str) -> Decimal:
    """Return the gross amount (including fee) for the given payment method."""
    return charge_for(subscription.open_amount(), method)


def create_gateway(
    subscription, method: str, success_url: str, cancel_url: str
) -> tuple[str, int, Decimal]:
    """
    Create a Payrexx hosted-checkout gateway.

    Returns (payment_link_url, gateway_id, gross_amount).
    Raises requests.HTTPError on API failure.
    """
    cfg = settings.PAYREXX
    gross = compute_gross(subscription, method)

    payload = {
        "amount": int(gross * 100),  # Payrexx expects cents
        "currency": "CHF",
        "referenceId": subscription.usi,
        "validity": GATEWAY_VALIDITY_MINUTES,
        "successRedirectUrl": success_url,
        "failedRedirectUrl": cancel_url,
        "cancelRedirectUrl": cancel_url,
        "fields[email][value]": subscription.user.email,
        "fields[forename][value]": subscription.user.first_name,
        "fields[surname][value]": subscription.user.last_name,
    }
    for i, pm in enumerate(_payment_methods(method)):
        payload[f"pm[{i}]"] = pm

    log.info(
        "Creating Payrexx gateway for subscription %s, method=%s, gross=CHF %s",
        subscription.usi,
        method,
        gross,
    )
    resp = requests.post(
        f"{PAYREXX_API_BASE}/Gateway/",
        params={"instance": cfg["instance"]},
        data=payload,
        headers={"X-API-KEY": cfg["api_key"]},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()["data"][0]
    return data["link"], data["id"], gross


def verify_webhook_signature(body: bytes, signature: str) -> bool:
    """
    Verify the X-Webhook-Signature header sent by Payrexx.
    Rejects everything when no signing key is configured.
    """
    key = settings.PAYREXX.get("webhook_signing_key", "")
    if not key:
        log.error("Payrexx webhook: no signing key configured, rejecting")
        return False
    expected = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
    # Bytes, as compare_digest rejects non-ASCII strings with an error
    return hmac.compare_digest(expected.encode(), signature.encode())

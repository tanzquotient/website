"""
Books Payrexx transactions reported by the webhook.

Money is never dropped: whatever cannot be credited to a subscription is stored
on a Payment in state MANUAL with `amount_to_reimburse` set.
"""

import logging
from decimal import Decimal

from django.db import transaction as db_transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from reversion import revisions as reversion

from courses.models import Subscribe, SubscribeState
from courses.models.choices import PaymentMethod
from payment.models import Payment, PayrexxGateway, SubscriptionPayment
from payment.models.choices import CreditDebit, State, Type
from payment.services.payrexx import charge_for, net_from_gross

log = logging.getLogger(__name__)

_FAILED_STATUSES = {
    "cancelled": PayrexxGateway.CANCELLED,
    "declined": PayrexxGateway.FAILED,
    "failed": PayrexxGateway.FAILED,
    "error": PayrexxGateway.FAILED,
    "expired": PayrexxGateway.EXPIRED,
}
_DISPUTE_STATUSES = {"disputed", "chargeback"}
_REFUND_STATUSES = {"refunded", "partially-refunded"}
# Payments recorded without a SubscriptionPayment
_PAID_OUTSIDE_WEBSITE = {
    PaymentMethod.COURSE,
    PaymentMethod.COUNTER,
    PaymentMethod.MANUAL,
}


class UnusableNotification(Exception):
    """The notification cannot be booked (yet), so Payrexx should send it again."""


def process_transaction(data: dict) -> None:
    status = data.get("status", "")
    if status == "confirmed":
        _book_payment(data)
    elif status in _DISPUTE_STATUSES:
        _queue_for_review(data, status)
    elif status in _REFUND_STATUSES:
        _book_refund(data)
    elif status in _FAILED_STATUSES:
        PayrexxGateway.objects.filter(
            gateway_id__in=_gateway_ids(data), status=PayrexxGateway.PENDING
        ).update(status=_FAILED_STATUSES[status])


def _gateway_ids(data: dict) -> list[int]:
    invoice = data.get("invoice") or {}
    candidates = [
        invoice.get("paymentRequestId"),
        invoice.get("paymentLinkId"),
        data.get("paymentLinkId"),
    ]
    return [int(c) for c in candidates if str(c).isdigit()]


def _find_gateway(
    data: dict, subscription: Subscribe, gross: Decimal
) -> PayrexxGateway | None:
    gateways = PayrexxGateway.objects.filter(subscription=subscription)
    by_id = gateways.filter(gateway_id__in=_gateway_ids(data)).first()
    if by_id:
        return by_id
    return gateways.filter(payment__isnull=True, gross_amount=gross).first()


def _checkout_method(data: dict, gateway: PayrexxGateway | None) -> str:
    """The `PayrexxGateway` method whose fee was added to the price."""
    if gateway:
        method = gateway.payment_method
    else:
        method = ((data.get("payment") or {}).get("brand") or "").lower()
    if method == PayrexxGateway.METHOD_TWINT:
        return PayrexxGateway.METHOD_TWINT
    return PayrexxGateway.METHOD_CARD


def _usi(data: dict) -> str:
    invoice = data.get("invoice") or {}
    return invoice.get("referenceId") or data.get("referenceId") or ""


def _payments_from_payrexx(transaction_id):
    return Payment.objects.filter(
        transaction_id=str(transaction_id), source=Payment.Source.PAYREXX
    )


def _flag(payment: Payment, note: str) -> None:
    """Put a payment in the manual queue, once per note."""
    if note in (payment.comment or ""):
        return
    payment.comment = f"{payment.comment or ''}\n{note}".strip()
    payment.state = State.MANUAL
    payment.save(update_fields=["comment", "state"])
    log.warning("Payrexx transaction %s: %s", payment.transaction_id, note)


@db_transaction.atomic
def _book_payment(data: dict) -> None:
    transaction_id = data.get("id")
    usi = _usi(data)
    gross = Decimal(data.get("amount") or 0) / 100
    currency = (data.get("invoice") or {}).get("currency") or "CHF"
    if gross <= 0:
        raise UnusableNotification(f"transaction {transaction_id} has no amount")

    # The lock serialises concurrent deliveries for the same subscription
    subscription = Subscribe.objects.select_for_update().filter(usi=usi).first()

    if _payments_from_payrexx(transaction_id).exists():
        log.info("Payrexx: transaction %s already booked", transaction_id)
        return

    gateway = _find_gateway(data, subscription, gross) if subscription else None
    method = _checkout_method(data, gateway)

    credited = Decimal(0)
    excess = gross
    if (
        subscription
        and subscription.state in SubscribeState.TO_PAY_STATES
        and currency == "CHF"
    ):
        open_amount = subscription.open_amount()
        net = net_from_gross(gross, method)
        credited = min(net, open_amount)
        # A payment that is not needed at all is returned in full, fee included
        if credited:
            # What rounding up the charge added is not the participant's to get back
            rounded_up = gross <= charge_for(open_amount, method)
            excess = Decimal(0) if rounded_up else net - credited

    comment = None
    if excess:
        comment = f"Payrexx: {currency} {excess} could not be credited, please check."
        log.warning("Payrexx transaction %s (%s): %s", transaction_id, usi, comment)

    date = parse_datetime(data.get("time") or "") or timezone.now()
    if timezone.is_naive(date):
        date = timezone.make_aware(date)

    payment = Payment.objects.create(
        transaction_id=str(transaction_id),
        amount=gross,
        amount_to_reimburse=excess,
        currency_code=currency,
        date=date,
        state=State.MANUAL if excess else State.PROCESSED,
        type=Type.SUBSCRIPTION_PAYMENT if subscription else Type.UNKNOWN,
        credit_debit=CreditDebit.CREDIT,
        source=Payment.Source.PAYREXX,
        remittance_user_string=usi,
        name=subscription.user.get_full_name() if subscription else None,
        comment=comment,
    )
    if not subscription:
        return

    SubscriptionPayment.objects.create(
        payment=payment, subscription=subscription, amount=credited
    )

    if gateway and gateway.payment_id is None:
        gateway.status = PayrexxGateway.COMPLETED
        gateway.payrexx_transaction_id = transaction_id
        gateway.payment = payment
        gateway.save(update_fields=["status", "payrexx_transaction_id", "payment"])

    if credited and subscription.open_amount().is_zero():
        subscription.mark_as_paid(
            PaymentMethod.TWINT
            if method == PayrexxGateway.METHOD_TWINT
            else PaymentMethod.CARD
        )


@db_transaction.atomic
def _queue_for_review(data: dict, reason: str) -> None:
    original_id = data.get("originalTransactionId")
    payments = _payments_from_payrexx(original_id or data["id"])
    # Without a reference, fall back to everything paid for the subscription
    if not original_id and not payments.exists() and _usi(data):
        payments = Payment.objects.filter(
            source=Payment.Source.PAYREXX,
            remittance_user_string=_usi(data),
            credit_debit=CreditDebit.CREDIT,
        )
    if not payments.exists():
        raise UnusableNotification(f"{reason}: unknown transaction {data['id']}")

    amount = Decimal(data.get("amount") or 0) / 100
    note = (
        f"Payrexx: {reason} (transaction {data['id']}, CHF {amount}), "
        "please check in Payrexx."
    )
    for payment in payments.select_for_update():
        _flag(payment, note)


@db_transaction.atomic
def _book_refund(data: dict) -> None:
    """
    Record a refund, which Payrexx sends as a transaction of its own with a
    negative amount. Only the amount paid is lowered: staff decide whether to
    reduce the price or ask for another payment.
    """
    original_id = data.get("originalTransactionId")
    refund = -Decimal(data.get("amount") or 0) / 100
    if not original_id or original_id == data["id"] or refund <= 0:
        _queue_for_review(data, f"{data['status']} in an unexpected format")
        return

    original = (
        _payments_from_payrexx(original_id)
        .filter(credit_debit=CreditDebit.CREDIT)
        .select_for_update()
        .first()
    )
    if not original:
        raise UnusableNotification(f"refund of unknown transaction {original_id}")
    if _payments_from_payrexx(data["id"]).exists():
        return

    # Marks all refunds of one payment; unlike the comment it is read-only
    reference = f"{original.remittance_user_string}/refund-of-{original_id}"
    payment = Payment.objects.create(
        transaction_id=str(data["id"]),
        amount=refund,
        currency_code=original.currency_code,
        date=timezone.now(),
        state=State.PROCESSED,
        type=Type.SUBSCRIPTION_PAYMENT,
        credit_debit=CreditDebit.DEBIT,
        source=Payment.Source.PAYREXX,
        remittance_user_string=reference,
        name=original.name,
        comment=f"Payrexx: refund of transaction {original_id}.",
    )

    # Money that was never credited is returned first
    from_excess = min(refund, original.amount_to_reimburse)
    if from_excess:
        original.amount_to_reimburse -= from_excess
        if not original.amount_to_reimburse:
            original.state = State.PROCESSED
        note = f"CHF {from_excess} of the excess refunded ({data['id']})."
        original.comment = f"{original.comment or ''}\n{note}".strip()
        original.save(update_fields=["amount_to_reimburse", "state", "comment"])

    allocation = original.subscription_payments.first()
    if not allocation:
        return
    subscription = Subscribe.objects.select_for_update().get(
        pk=allocation.subscription_id
    )
    already = sum(
        sp.amount
        for sp in SubscriptionPayment.objects.filter(
            payment__remittance_user_string=reference
        )
    )
    # The processing fee is not part of the price, so it is not taken off it
    lowered = min(refund - from_excess, allocation.amount + already)
    if lowered <= 0:
        return

    SubscriptionPayment.objects.create(
        payment=payment, subscription=subscription, amount=-lowered
    )

    # Only confirmed subscriptions can be paid again
    still_covered = (
        subscription.price_after_reductions() <= subscription.sum_of_payments()
    )
    if subscription.state != SubscribeState.PAID or still_covered:
        return
    if subscription.paymentmethod in _PAID_OUTSIDE_WEBSITE:
        _flag(
            original,
            f"Payrexx: refund {data['id']} of a subscription marked paid by staff "
            "or partly paid outside the website, please check what is still owed.",
        )
    else:
        with reversion.create_revision():
            subscription.state = SubscribeState.CONFIRMED
            subscription.paymentmethod = None
            subscription.save()
            reversion.set_comment(f"Reopened: Payrexx refund {data['id']}")

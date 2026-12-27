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
from payment.services.payrexx import net_from_gross

log = logging.getLogger(__name__)

REFERENCE_PREFIX = "payrexx-"

_FAILED_STATUSES = {
    "cancelled": PayrexxGateway.CANCELLED,
    "declined": PayrexxGateway.FAILED,
    "failed": PayrexxGateway.FAILED,
    "error": PayrexxGateway.FAILED,
    "expired": PayrexxGateway.EXPIRED,
}
_DISPUTE_STATUSES = {"disputed", "chargeback"}
_REFUND_STATUSES = {"refunded", "partially-refunded"}


def process_transaction(data: dict) -> None:
    status = data.get("status", "")
    if status == "confirmed":
        _book_payment(data)
    elif status in _DISPUTE_STATUSES:
        _queue_for_review(data.get("originalTransactionId") or data.get("id"), status)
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


def _payment_method(data: dict, gateway: PayrexxGateway | None) -> str:
    # The checkout decided which fee was added to the price
    if gateway:
        method = gateway.payment_method
    else:
        method = ((data.get("payment") or {}).get("brand") or "").lower()
    return PaymentMethod.TWINT if method == "twint" else PaymentMethod.CARD


def _payments_from_payrexx(transaction_id):
    return Payment.objects.filter(
        transaction_id=str(transaction_id),
        remittance_user_string__startswith=REFERENCE_PREFIX,
    )


@db_transaction.atomic
def _book_payment(data: dict) -> None:
    transaction_id = data.get("id")
    invoice = data.get("invoice") or {}
    usi = invoice.get("referenceId") or data.get("referenceId") or ""
    gross = Decimal(data.get("amount") or 0) / 100
    currency = invoice.get("currency") or "CHF"

    # The lock serialises concurrent deliveries for the same subscription
    subscription = Subscribe.objects.select_for_update().filter(usi=usi).first()

    if _payments_from_payrexx(transaction_id).exists():
        log.info("Payrexx: transaction %s already booked", transaction_id)
        return

    gateway = _find_gateway(data, subscription, gross) if subscription else None
    method = _payment_method(data, gateway)

    credited = Decimal(0)
    excess = gross
    if (
        subscription
        and subscription.state in SubscribeState.TO_PAY_STATES
        and currency == "CHF"
    ):
        net = net_from_gross(
            gross, "twint" if method == PaymentMethod.TWINT else "card"
        )
        credited = min(net, subscription.open_amount())
        excess = net - credited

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
        remittance_user_string=f"{REFERENCE_PREFIX}{usi}",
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
        subscription.mark_as_paid(method)


@db_transaction.atomic
def _queue_for_review(original_id, reason: str) -> None:
    payment = _payments_from_payrexx(original_id).select_for_update().first()
    if not payment:
        log.error("Payrexx: %s for unknown transaction %s", reason, original_id)
        return

    # A repeated delivery must not reopen a payment that was already dealt with
    note = f"Payrexx: {reason}, please check in Payrexx."
    if note in (payment.comment or ""):
        return
    payment.comment = f"{payment.comment or ''}\n{note}".strip()
    payment.state = State.MANUAL
    payment.save(update_fields=["comment", "state"])
    log.warning("Payrexx transaction %s: %s", original_id, reason)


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
        _queue_for_review(original_id or data["id"], "refund in an unexpected format")
        return

    original = (
        _payments_from_payrexx(original_id)
        .filter(credit_debit=CreditDebit.CREDIT)
        .select_for_update()
        .first()
    )
    if not original:
        log.error("Payrexx: refund of unknown transaction %s", original_id)
        return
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
    if subscription.state == SubscribeState.PAID and not still_covered:
        with reversion.create_revision():
            subscription.state = SubscribeState.CONFIRMED
            subscription.paymentmethod = None
            subscription.save()
            reversion.set_comment(f"Reopened: Payrexx refund {data['id']}")

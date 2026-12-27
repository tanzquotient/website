from decimal import Decimal
from functools import cached_property

from django.core.exceptions import ValidationError
from django.db import models

from courses.models import Subscribe

from . import Payment
from .choices import CreditDebit


class SubscriptionPayment(models.Model):
    """
    A Subscription Payment is a matched intermediate object.
    It also registers how much of the original amount of the associated payment
    is actually utilized
    """

    payment = models.ForeignKey(
        Payment, related_name="subscription_payments", on_delete=models.PROTECT
    )
    subscription = models.ForeignKey(
        Subscribe, related_name="subscription_payments", on_delete=models.PROTECT
    )
    amount = models.DecimalField(decimal_places=2, max_digits=6)

    @cached_property
    def overpayment(self) -> Decimal:
        """Excess of the payment, listed once: on its last subscription."""
        outgoing = self.payment.credit_debit == CreditDebit.DEBIT
        if outgoing or not self.payment.amount_to_reimburse:
            return Decimal(0)

        links = self.payment.subscription_payments.select_related("subscription")
        links = list(links.order_by("pk"))
        linked = {link.subscription.usi.lower() for link in links}
        # Money meant for a subscription that could not be linked is not excess
        if any(usi.lower() not in linked for usi in self.payment.named_usis()):
            return Decimal(0)
        if links[-1].pk != self.pk:
            return Decimal(0)
        return self.payment.amount_to_reimburse

    @property
    def received_amount(self) -> Decimal:
        return self.amount + self.overpayment

    def clean(self):
        # Don't allow larger amount then available amount of payment
        if self.amount and (self.amount > self.payment.amount):
            raise ValidationError(
                "The available payment amount is not sufficient to allow "
                f"the association of {self.amount}."
            )

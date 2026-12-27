from __future__ import annotations

import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import (
    PROTECT,
    BooleanField,
    CharField,
    CheckConstraint,
    DateField,
    DecimalField,
    FileField,
    ForeignKey,
    Model,
    Q,
)
from django.utils.translation import gettext_lazy as _
from reversion import revisions as reversion

from courses.models import Subscribe, SubscribeState
from utils import CodeGenerator

PDF_FIELDS = ("key", "amount", "issued", "expires")


def default_expiry() -> datetime.date:
    today = datetime.date.today()
    return today.replace(year=today.year + 5)


def generate_key() -> str:
    voucher_key = CodeGenerator.short_uuid_without_ambiguous_characters()
    return (
        voucher_key
        if not Voucher.objects.filter(key=voucher_key).exists()
        else generate_key()
    )


@reversion.register()
class Voucher(Model):
    purpose = ForeignKey("VoucherPurpose", related_name="vouchers", on_delete=PROTECT)
    amount = DecimalField(
        blank=True,
        null=True,
        max_digits=6,
        decimal_places=2,
        help_text=_("Value of the voucher in CHF."),
    )
    key = CharField(
        max_length=8,
        unique=True,
        default=generate_key,
        help_text=_("Used to redeem voucher."),
    )
    issued = DateField(auto_now_add=True)
    expires = DateField(
        blank=True,
        null=True,
        default=default_expiry,
        help_text=_("If not set, the voucher will not expire."),
    )
    used = BooleanField(default=False)
    pdf_file = FileField(
        upload_to="voucher/", null=True, blank=True, help_text=_("Will be generated.")
    )
    subscription = ForeignKey(
        "Subscribe",
        blank=True,
        null=True,
        on_delete=PROTECT,
        help_text=_("The voucher was applied for this subscription."),
    )
    comment = CharField(
        max_length=200,
        blank=True,
        null=True,
        help_text=_("Optional description of the purpose of the voucher."),
    )
    sent_to = ForeignKey(
        to=User,
        related_name="voucher",
        on_delete=PROTECT,
        blank=True,
        null=True,
        help_text=_("User that the voucher was sent to."),
    )

    class Meta:
        constraints = [
            CheckConstraint(
                name="amount is non-null and positive",
                condition=Q(amount__isnull=False) & Q(amount__gt=0),
            ),
        ]
        ordering = ["-issued", "-expires"]

    def save(self, *args, **kwargs) -> None:
        if not self.issued:
            self.issued = datetime.date.today()
        if self._pdf_needs_update():
            from payment.utils import generate_voucher_pdf

            pdf_file = generate_voucher_pdf(voucher=self)
            self.pdf_file.save(pdf_file.name, pdf_file, save=False)
        super().save(*args, **kwargs)

    def _pdf_needs_update(self) -> bool:
        if self._state.adding or not self.pdf_file:
            return True
        # Only re-render when a value printed on the PDF changed
        stored = Voucher.objects.filter(pk=self.pk).values(*PDF_FIELDS).first()
        return stored is None or any(
            stored[field] != getattr(self, field) for field in PDF_FIELDS
        )

    def apply_to(
        self, subscription: Subscribe, user: User
    ) -> tuple[bool, Voucher | None]:
        with transaction.atomic():
            locked_voucher = Voucher.objects.select_for_update().get(pk=self.pk)
            if locked_voucher.used:
                return subscription.paid(), None

            locked_subscription = Subscribe.objects.select_for_update().get(
                pk=subscription.pk
            )

            if locked_subscription.state not in SubscribeState.TO_PAY_STATES:
                return False, None

            open_amount_before = locked_subscription.open_amount()
            if open_amount_before.is_zero():
                locked_subscription.mark_as_paid_if_covered(user)
                return True, None

            reduction_amount = locked_voucher.get_reduction_amount(
                base_value=locked_subscription.get_price_to_pay()
            )

            voucher_for_remainder = None
            if open_amount_before < reduction_amount:
                remainder = reduction_amount - open_amount_before
                reduction_amount = open_amount_before
                with reversion.create_revision():
                    comment = (
                        f"Automatically generated due to remaining value after applying"
                        f" voucher {locked_voucher.key} for {locked_subscription}"
                    )
                    voucher_for_remainder = Voucher.objects.create(
                        amount=remainder,
                        purpose=locked_voucher.purpose,
                        expires=locked_voucher.expires,
                        sent_to=user,
                        comment=comment,
                    )
                    reversion.set_user(user)
                    reversion.set_comment(comment)

            if reduction_amount > 0:
                locked_subscription.apply_price_reduction(
                    reduction_amount, locked_voucher, user
                )

            locked_voucher.mark_as_used(
                locked_subscription,
                user,
                comment=f"Used to pay subscription {locked_subscription.usi}.",
            )

            return locked_subscription.paid(), voucher_for_remainder

    def get_reduction_amount(self, base_value: Decimal) -> Decimal:
        return self.amount

    def mark_as_used(
        self,
        subscription: Subscribe | None = None,
        user: User | None = None,
        comment: str | None = None,
    ) -> None:
        with transaction.atomic(), reversion.create_revision():
            self.used = True
            self.subscription = subscription  # which subscription was paid
            self.save()
            if user and not user.is_anonymous:
                reversion.set_user(user)
            reversion.set_comment("Marked as used. " + (comment or ""))

    def value_string(self) -> str:
        # An unsaved or just created voucher may still hold an int
        amount = Decimal(self.amount)
        decimals = 0 if amount == amount.to_integral_value() else 2
        return f"{amount:.{decimals}f} CHF"

    def __str__(self) -> str:
        return f"{self.key}: {self.value_string()}, issued on {self.issued}"

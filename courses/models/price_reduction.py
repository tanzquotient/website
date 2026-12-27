from __future__ import annotations

from django.db.models import (
    CASCADE,
    PROTECT,
    CharField,
    DateTimeField,
    DecimalField,
    ForeignKey,
    Model,
)


class PriceReduction(Model):
    subscription = ForeignKey(
        "Subscribe", related_name="price_reductions", on_delete=CASCADE
    )
    amount = DecimalField(decimal_places=2, max_digits=6)
    used_voucher = ForeignKey(
        "Voucher",
        related_name="price_reductions",
        blank=True,
        null=True,
        on_delete=PROTECT,
    )
    comment = CharField(max_length=128, blank=True, null=True)
    created_at = DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.amount}"

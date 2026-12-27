from __future__ import annotations

import datetime
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    PROTECT,
    BooleanField,
    CharField,
    DateTimeField,
    DecimalField,
    ForeignKey,
    Model,
    TextField,
    UniqueConstraint,
)
from django.utils.translation import gettext_lazy as _
from reversion import revisions as reversion
from reversion.models import Version

from courses import managers
from utils import CodeGenerator

from . import (
    LeadFollow,
    MatchingState,
    Offering,
    PaymentMethod,
    PriceReduction,
    SubscribeState,
)


@reversion.register()
class Subscribe(Model):
    # Identifying data
    user = ForeignKey(to=User, related_name="subscriptions", on_delete=PROTECT)
    course = ForeignKey(to="Course", related_name="subscriptions", on_delete=PROTECT)

    # Partner, matching, lead/follow preference
    partner = ForeignKey(
        User,
        related_name="subscriptions_as_partner",
        blank=True,
        null=True,
        on_delete=PROTECT,
    )
    matching_state = CharField(
        max_length=30,
        blank=False,
        null=False,
        db_index=True,
        choices=MatchingState.CHOICES,
        default=MatchingState.UNKNOWN,
    )
    lead_follow = CharField(
        max_length=1,
        blank=False,
        null=False,
        default=LeadFollow.NO_PREFERENCE,
        choices=LeadFollow.CHOICES,
    )

    # Experience and comment
    experience = TextField(blank=True, null=True)
    comment = TextField(blank=True, null=True)
    comment.help_text = "A optional comment made by the user during subscription."

    # Timestamp and State
    date = DateTimeField(blank=False, null=False, auto_now_add=True)
    date.help_text = "The date/time when the subscription was made."
    state = CharField(
        max_length=30,
        blank=False,
        null=False,
        db_index=True,
        choices=SubscribeState.CHOICES,
    )

    # Payment stuff
    usi = CharField(
        max_length=6,
        blank=True,
        null=False,
        default=CodeGenerator.short_uuid_without_ambiguous_characters,
        unique=True,
    )
    usi.help_text = "Unique subscription identifier: Randomly generated"
    price_to_pay = DecimalField(
        blank=True, null=True, default=None, decimal_places=2, max_digits=6
    )
    paymentmethod = CharField(
        max_length=30, choices=PaymentMethod.CHOICES, blank=True, null=True
    )
    personal_data_sharing = BooleanField(
        help_text=(
            "If True, the subscriber agreed to share personal "
            "data at the time of this subscription."
        ),
    )

    # Objects
    objects = managers.SubscribeQuerySet.as_manager()

    class Meta:
        constraints = [
            UniqueConstraint(fields=["user", "course"], name="unique_user_course")
        ]

    def generate_usi(self) -> str:
        if self.usi:
            return self.usi  # Be sure to not regenerate USI
        usi = CodeGenerator.short_uuid_without_ambiguous_characters()
        return (
            usi
            if not Subscribe.objects.filter(usi=usi).exists()
            else self.generate_usi()
        )

    def is_active(self) -> bool:
        return self.state not in SubscribeState.REJECTED_STATES

    def is_accepted(self) -> bool:
        return self.state in SubscribeState.ACCEPTED_STATES

    def is_admitted(self) -> bool:
        return self.state not in SubscribeState.REJECTED_STATES + [
            SubscribeState.WAITING_LIST
        ]

    def is_matched(self) -> bool:
        return self.is_active() and self.matching_state in MatchingState.MATCHED_STATES

    def is_couple(self) -> bool:
        return self.matching_state == MatchingState.COUPLE

    def is_single_with_preference(self, lead_or_follow: str) -> bool:
        return (
            self.is_active()
            and self.matching_state in MatchingState.TO_MATCH_STATES
            and self.lead_follow == lead_or_follow
        )

    def is_waiting_list(self) -> bool:
        return self.state == SubscribeState.WAITING_LIST

    def get_offering(self) -> Offering:
        return self.course.offering

    get_offering.short_description = "Offering"

    def get_user_gender(self) -> str:
        return self.user.profile.gender

    get_user_gender.short_description = "Gender"

    def get_user_email(self) -> str:
        return self.user.email

    get_user_email.short_description = "Email"

    def get_user_mobile(self) -> str:
        return self.user.profile.phone_number

    get_user_mobile.short_description = "Mobile"

    def get_user_body_height(self) -> int:
        return self.user.profile.body_height

    get_user_body_height.short_description = "Body height"

    def get_user_student_status(self) -> str:
        return self.user.profile.student_status

    get_user_student_status.short_description = "Student"

    def get_position_on_waiting_list(self) -> int:
        if self.state != SubscribeState.WAITING_LIST:
            return 0

        if self.matching_state not in MatchingState.MATCHED_STATES:
            return self.course.get_waiting_list_length(
                lead_follow=self.lead_follow, until_subscribe=self
            )

        earliest_subscribe = (
            self
            if self.date < self.get_partner_subscription().date
            else self.get_partner_subscription()
        )
        return self.course.get_waiting_list_length(
            worst_case=True, until_subscribe=earliest_subscribe
        )

    def assign_state(self, queued_before: datetime.datetime | None = None) -> None:
        if self.matching_state not in MatchingState.MATCHED_STATES:
            self.state = (
                SubscribeState.NEW
                if self.course.has_free_places_for(self.lead_follow, queued_before)
                else SubscribeState.WAITING_LIST
            )
        else:
            self.state = (
                SubscribeState.NEW
                if all(
                    self.course.has_free_places_for(lead_follow, queued_before)
                    for lead_follow in [LeadFollow.LEAD, LeadFollow.FOLLOW]
                )
                else SubscribeState.WAITING_LIST
            )

    """"
    ----------------------------------------------------------------
    Payment
    ----------------------------------------------------------------
    """

    def paid(self) -> bool:
        if self.state in SubscribeState.PAID_STATES:
            return True
        return (
            self.state in SubscribeState.TO_PAY_STATES and self.open_amount().is_zero()
        )

    def get_last_updated_date(self) -> datetime.date | None:
        return (
            Version.objects.get_for_object(self)
            .order_by("revision__date_created")
            .last()
            .revision.date_created.date()
        )

    def is_to_pay_for(
        self, extra_time: datetime.timedelta = datetime.timedelta(days=7)
    ):
        if self.get_last_updated_date() is None:
            return False

        return (
            self.state in SubscribeState.TO_PAY_STATES
            and self.get_last_updated_date() + extra_time < datetime.date.today()
        )

    def is_payment_overdue(self) -> bool:
        if self.paid() or self.state not in SubscribeState.TO_PAY_STATES:
            return False

        return (
            self.course.offering.is_over()
            and self.course.has_started_for(datetime.timedelta(weeks=8))
            and self.is_to_pay_for(datetime.timedelta(weeks=8))
        )

    def mark_as_paid(self, payment_method, user=None) -> bool:
        if self.state != SubscribeState.CONFIRMED:
            return False

        with transaction.atomic():
            # Another payment may have arrived since this object was loaded
            stored = Subscribe.objects.select_for_update().filter(pk=self.pk)
            if stored.values_list("state", flat=True).get() != SubscribeState.CONFIRMED:
                return False

            with reversion.create_revision():
                self.state = SubscribeState.PAID
                self.paymentmethod = payment_method
                self.save()
                if user is not None:
                    reversion.set_user(user)
                reversion.set_comment(f"Paid using payment method {payment_method}")

        if payment_method in [
            PaymentMethod.ONLINE,
            PaymentMethod.CARD,
            PaymentMethod.TWINT,
        ]:
            from courses.emailcenter import send_online_payment_successful

            send_online_payment_successful(self)
        return True

    def mark_as_paid_if_covered(self, user=None) -> bool:
        """Marks as paid if nothing is left to pay, without sending an email."""
        if self.state not in SubscribeState.TO_PAY_STATES or not self.paid():
            return False

        if self.price_reductions.filter(used_voucher__isnull=False).exists():
            method = PaymentMethod.VOUCHER
        elif self.subscription_payments.exists():
            method = PaymentMethod.MANUAL
        else:
            method = PaymentMethod.PRICE_REDUCTION
        return self.mark_as_paid(method, user)

    def _compute_price_to_pay(self) -> Decimal:
        if self.user.profile.is_student():
            return self.course.price_with_legi or Decimal(0)
        return self.course.price_without_legi or Decimal(0)

    def generate_price_to_pay(self) -> None:
        self.price_to_pay = self._compute_price_to_pay()

    def get_price_to_pay(self) -> Decimal:
        if self.price_to_pay is None:
            self.generate_price_to_pay()
            self.save()
        return Decimal(self.price_to_pay)

    def price_after_reductions(self) -> Decimal:
        return self.get_price_to_pay() - self.sum_of_reductions()

    def sum_of_reductions(self) -> Decimal:
        sum_of_reductions = Decimal(0)

        # Add up reductions
        for price_reduction in self.price_reductions.all():
            sum_of_reductions += price_reduction.amount

        return sum_of_reductions

    def sum_of_payments(self) -> Decimal:
        sum_of_payments = 0

        # Add subscription payments
        for payment in self.subscription_payments.all():
            sum_of_payments += payment.amount

        return Decimal(sum_of_payments)

    def open_amount(self) -> Decimal:
        if self.state in SubscribeState.PAID_STATES:
            return Decimal(0)

        open_amount = self.price_after_reductions() - self.sum_of_payments()

        # Open amount is non-negative
        return max(Decimal(0), open_amount)

    def apply_price_reduction(
        self, amount: Decimal, voucher, user: User | None = None
    ) -> Decimal:
        PriceReduction.objects.create(
            subscription=self,
            amount=amount,
            used_voucher=voucher,
            comment=f"Applied voucher {voucher.key}",
        )

        open_amount = self.open_amount()
        if open_amount.is_zero():
            self.mark_as_paid(PaymentMethod.VOUCHER, user)

        return open_amount

    def get_last_payment_reminder(self) -> datetime.date | None:
        q = self.payment_reminders
        if q.count():
            return q.first().date
        else:
            return None

    """"
    ----------------------------------------------------------------
    Partner & Matching
    ----------------------------------------------------------------
    """

    def derive_matching_state(self) -> None:
        """derives the matching state from the current information (if couple course and if partner set or not)"""
        if self.course.type.couple_course:
            if self.partner is None:
                if self.matching_state not in [
                    MatchingState.TO_MATCH,
                    MatchingState.TO_REMATCH,
                ]:
                    self.matching_state = MatchingState.TO_MATCH
            else:
                if self.matching_state in [
                    MatchingState.TO_MATCH,
                    MatchingState.TO_REMATCH,
                ]:
                    self.matching_state = MatchingState.MATCHED
        else:
            self.matching_state = MatchingState.NOT_REQUIRED
            # DO NOT save here since this method is also called from save()

    def get_partner_name(self) -> str | None:
        if not self.partner:
            return None
        return f"{self.partner.first_name} {self.partner.last_name}"

    def share_partner_personal_data(self) -> bool:
        if not self.partner:
            return False
        partner_sub = self.get_partner_subscription()
        if not partner_sub:
            return False
        # for personal data sharing, both users need to be
        # currently opted in, and need to have been opted in
        # at the time of subscription
        return (
            self.user.profile.personal_data_sharing
            and self.partner.profile.personal_data_sharing
            and self.personal_data_sharing
            and partner_sub.personal_data_sharing
        )

    def get_assigned_role_str(self) -> str:
        role = self.assigned_role()
        if role == LeadFollow.NO_PREFERENCE:
            return str(_("no preference"))
        if not self.was_role_assigned():
            if role == LeadFollow.LEAD:
                return str(_("leader"))
            return str(_("follower"))
        else:
            if role == LeadFollow.LEAD:
                return str(_("no preference, assigned as leader"))
            return str(_("no preference, assigned as follower"))

    def assigned_role(self) -> str:
        # User specified role
        if self.lead_follow != LeadFollow.NO_PREFERENCE:
            return self.lead_follow

        # Role specified by partner
        partner_subscription = self.get_partner_subscription()
        if partner_subscription is not None:
            return LeadFollow.partner(partner_subscription.lead_follow)

        # No role specified and no partner
        return LeadFollow.NO_PREFERENCE

    def is_role_specified(self) -> bool:
        return self.assigned_role() != LeadFollow.NO_PREFERENCE

    def was_role_assigned(self) -> bool:
        return (
            self.lead_follow == LeadFollow.NO_PREFERENCE
            and self.assigned_role() != LeadFollow.NO_PREFERENCE
        )

    def get_partner_subscription(self) -> Subscribe | None:
        if self.partner_id is None:
            return None

        partner_subscriptions = [
            s for s in self.course.subscriptions.all() if s.user_id == self.partner_id
        ]
        if len(partner_subscriptions) == 1:
            return partner_subscriptions[0]

    def clean(self) -> None:
        # Don't allow subscriptions with partner equals to subscriber
        if self.partner == self.user:
            raise ValidationError(
                "Subscriptions with yourself as the partner are not allowed."
            )

    def save(self, *args, **kwargs) -> None:
        if getattr(self, "_state", None) and getattr(self._state, "adding", False):
            self.personal_data_sharing = self.user.profile.personal_data_sharing
        self.derive_matching_state()
        if not self.usi:
            self.usi = self.generate_usi()
        if self.price_to_pay is None:
            self.generate_price_to_pay()
        if not self.state:
            self.assign_state()

        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs) -> None:
        if self.state != SubscribeState.NEW:
            messages.add_message(
                None, messages.ERROR, "Cannot delete non-NEW subscription."
            )
        else:
            super().delete(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.user.get_full_name()} subscribes to {self.course}"

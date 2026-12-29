from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from numbers import Number
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from djangocms_text.fields import HTMLField
from parler.models import TranslatableModel, TranslatedFields
from reversion import revisions as reversion

from courses import managers
from courses.models.choices import (
    CourseSubscriptionType,
    LeadFollow,
    MatchingState,
    RejectionReason,
    SubscribeState,
    Weekday,
)
from courses.models.style import Style

if TYPE_CHECKING:
    from courses.models import (
        CourseType,
        IrregularLesson,
        LessonOccurrence,
        LessonOccurrenceData,
        Offering,
        Period,
        RegularLesson,
        RegularLessonException,
        Room,
        Subscribe,
    )
    from survey.models import Survey
from partners.models import Partner
from utils import TranslationUtils
from utils.helpers import optional_max, optional_min


class Course(TranslatableModel):
    # Mandatory fields
    offering = models.ForeignKey("Offering", on_delete=models.PROTECT)
    name = models.CharField(max_length=255, blank=False)
    name.help_text = (
        "This name is just for reference and is not displayed anywhere on the website."
    )
    type = models.ForeignKey(
        "CourseType",
        related_name="courses",
        blank=False,
        null=False,
        on_delete=models.PROTECT,
    )
    type.help_text = (
        "The name of the course type is displayed on the website as the course title."
    )
    subscription_type = models.CharField(
        max_length=20,
        blank=False,
        null=False,
        choices=CourseSubscriptionType.CHOICES,
        default=CourseSubscriptionType.REGULAR,
    )
    display = models.BooleanField(default=True)
    display.help_text = (
        "Defines if this course should be displayed on the website (only if the "
        "offering is displayed too). The staff preview page shows it either way "
        'if the offering has "preview" ticked.'
    )
    active = models.BooleanField(default=True)
    active.help_text = (
        "Defines if clients can subscribe to this course "
        "(if checked, course is active if offering is active)."
    )
    early_signup = models.BooleanField(
        default=True,
        help_text=_(
            "Defines if users eligible for early sign-up "
            "can subscribe to this course "
            "(if checked, course early sign-up is enabled "
            "if offering early sign-up is enabled)."
        ),
    )
    opens_soon = models.BooleanField(
        default=False,
        help_text="If set to true, the sign up page says "
        '"opens soon" instead of "closed"',
    )
    cancelled = models.BooleanField(
        default=False, help_text="Indicates if this course is cancelled"
    )
    experience_mandatory = models.BooleanField(
        default=False,
        help_text="If enabled, people registering for this course need to state their "
        "experience.",
    )
    completed = models.BooleanField(
        default=False, help_text="If true, will disable teachers presence editing."
    )
    partner_required_at_signup = models.BooleanField(
        default=False,
        help_text=("If enabled, users may only sign up with a partner."),
    )

    # Optional - apply to all course types
    room = models.ForeignKey(
        "Room", related_name="courses", blank=True, null=True, on_delete=models.PROTECT
    )
    period = models.ForeignKey(
        "Period",
        blank=True,
        null=True,
        on_delete=models.PROTECT,
    )
    period.help_text = (
        "You can set a custom period for this course here. "
        "If this is left empty, the period from the offering is taken. "
    )

    # Translated fields
    translations = TranslatedFields(
        description=HTMLField(
            verbose_name="[TR] Description",
            blank=True,
            null=True,
            help_text="Description specific for this course. "
            "(Gets displayed combined with the description of the course style)",
        ),
        information_for_participants_teachers=HTMLField(
            verbose_name="[TR] Information for participants (editable by teachers)",
            blank=True,
            null=True,
            help_text=_(
                "Shown only to participants of the course on the course page. Can be set by teachers in the frontend."
            ),
        ),
        information_for_participants_admin=HTMLField(
            verbose_name="[TR] Information for participants (editable by admins only)",
            blank=True,
            null=True,
            help_text=_(
                "Shown only to participants of the course on the course page. Cannot be set by teachers in the frontend."
            ),
        ),
    )

    # For regular courses only
    min_subscribers = models.IntegerField(blank=True, null=True)
    max_subscribers = models.IntegerField(blank=True, null=True)

    # For external courses only
    external_url = models.URLField(max_length=500, blank=True, null=True)
    partner = models.ForeignKey(
        to=Partner,
        on_delete=models.SET_NULL,
        related_name="courses",
        blank=True,
        null=True,
    )

    # Pricing
    price_with_legi = models.DecimalField(
        blank=True, null=True, decimal_places=2, max_digits=6, default=Decimal(40)
    )
    price_without_legi = models.DecimalField(
        blank=True, null=True, decimal_places=2, max_digits=6, default=Decimal(80)
    )
    price_special = models.CharField(max_length=255, blank=True, null=True)
    price_special.help_text = "Set this only if you want a different price schema."
    payrexx_enabled = models.BooleanField(
        default=False,
        help_text="If enabled, participants can pay for this course via Payrexx (TWINT or card).",
    )

    # Relations
    subscribers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        through="Subscribe",
        related_name="courses",
        through_fields=("course", "user"),
    )

    objects = managers.CourseManager()

    def save(self, *args, **kwargs):
        if self.subscription_type == CourseSubscriptionType.EXTERNAL or self.cancelled:
            self.completed = True
        super().save(*args, **kwargs)

    def clean(self):
        # it is ticked by default, which must not block creating a course
        if self._state.adding and not self.type.predecessors.exists():
            self.early_signup = False

        if self.early_signup and not self.type.predecessors.exists():
            # disallow enabling early signup altogether
            raise ValidationError(
                {
                    "early_signup": (
                        "Early sign-up cannot be enabled for this "
                        "course as no predecessors are set for its type, "
                        "or its type hasn't been selected."
                    )
                }
            )

        # `partner_required_at_signup` is only meaningful for course
        # types that are couple courses
        if self.partner_required_at_signup and not self.type.couple_course:
            raise ValidationError(
                {
                    "partner_required_at_signup": _(
                        "A course can be marked 'partner required at signup' "
                        "only if its course type is a couple course."
                    )
                }
            )

    def participatory(self) -> list[Subscribe]:
        return [s for s in self.subscriptions.all() if s.is_accepted()]

    def participants(self) -> set[User]:
        return {subscription.user for subscription in self.participatory()}

    def subscribed_user_ids(self) -> set[int]:
        return {
            subscription.user_id
            for subscription in self.subscriptions.all()
            if subscription.is_admitted()
        }

    def waiting_list_user_ids(self) -> set[int]:
        return {
            subscription.user_id
            for subscription in self.subscriptions.waiting_list().all()
        }

    def payment_totals(self) -> dict[str, Number]:
        """calculate different statistics in one method (performance optimization)"""
        totals = defaultdict(Decimal)
        accepted = self.subscriptions.accepted().prefetch_related(
            "price_reductions", "subscription_payments"
        )

        for subscription in accepted.all():
            totals["to_pay"] += subscription.get_price_to_pay()
            totals["paid"] += subscription.sum_of_payments()
            totals["reductions"] += subscription.sum_of_reductions()
            totals["to_pay_after_reductions"] += subscription.price_after_reductions()
            totals["open_amount"] += subscription.open_amount()

        totals["difference"] = totals["to_pay_after_reductions"] - totals["paid"]

        return totals

    @cached_property
    def format_teachers(self) -> str:
        names = [
            t.profile.display_name or t.get_full_name() for t in self.get_teachers()
        ]
        if not names:
            return ""
        if len(names) == 1:
            return names[0]
        return " & ".join([", ".join(names[:-1]), names[-1]])

    def get_teachers(self) -> list[User]:
        return [t.teacher for t in self.teaching.all()]

    def get_responsible(self) -> list[User]:
        return self.get_teachers()

    def get_participants(self) -> set[User]:
        return self.participants()

    def surveys(self) -> set[Survey]:
        return {
            survey_instance.survey for survey_instance in self.survey_instances.all()
        }

    format_teachers.short_description = "Teachers"

    def get_teacher_ids(self) -> set[int]:
        return {t.teacher_id for t in self.teaching.all()}

    def format_prices(self) -> str:
        from courses.services import format_prices

        return format_prices(
            self.price_with_legi, self.price_without_legi, self.price_special
        )

    format_prices.short_description = "Prices"

    def get_period(self) -> Period:
        return self.period or self.offering.period

    def show_free_places_count(self) -> bool:
        return self.max_subscribers is not None

    def has_free_places(self) -> bool:
        return self.max_subscribers is None or self.get_free_places_count > 0

    @cached_property
    def has_free_places_for_leaders(self) -> bool:
        return self.has_free_places_for(LeadFollow.LEAD)

    @cached_property
    def has_free_places_for_followers(self) -> bool:
        return self.has_free_places_for(LeadFollow.FOLLOW)

    def has_free_places_for(
        self, lead_or_follow, queued_before: datetime | None = None
    ) -> bool:
        course_subscriptions = list(self.subscriptions.all())

        if self.max_subscribers is None:
            return True

        free_places = self.free_places_count(queued_before)
        if free_places == 0:
            return False

        if not self.type.couple_course:
            return True

        matched_subscribes_per_preference = (
            len(
                [
                    s
                    for s in course_subscriptions
                    if s.is_matched()
                    and (
                        queued_before is None
                        or s.is_admitted()
                        or s.date < queued_before
                    )
                ]
            )
            / 2
        )
        single_subscribes_lead = len(
            [
                s
                for s in course_subscriptions
                if s.is_admitted() and s.is_single_with_preference(LeadFollow.LEAD)
            ]
        )
        single_subscribes_follow = len(
            [
                s
                for s in course_subscriptions
                if s.is_admitted() and s.is_single_with_preference(LeadFollow.FOLLOW)
            ]
        )
        single_subscribes_no_preference = len(
            [
                s
                for s in course_subscriptions
                if s.is_admitted()
                and s.is_single_with_preference(LeadFollow.NO_PREFERENCE)
            ]
        )
        while single_subscribes_no_preference > 1 or (
            single_subscribes_no_preference > 0
            and single_subscribes_lead != single_subscribes_follow
        ):
            if single_subscribes_lead < single_subscribes_follow:
                single_subscribes_lead += 1
                single_subscribes_no_preference -= 1
            elif single_subscribes_follow < single_subscribes_lead:
                single_subscribes_follow += 1
                single_subscribes_no_preference -= 1
            else:
                single_subscribes_lead += 1
                single_subscribes_follow += 1
                single_subscribes_no_preference -= 2

        if lead_or_follow == LeadFollow.NO_PREFERENCE:
            return (
                matched_subscribes_per_preference
                + min(single_subscribes_lead, single_subscribes_follow)
                < self.max_subscribers / 2
            )

        return (
            matched_subscribes_per_preference
            + (
                single_subscribes_lead
                if lead_or_follow == LeadFollow.LEAD
                else single_subscribes_follow
            )
            < self.max_subscribers / 2
        )

    def active_subscriptions_count(self) -> int:
        return len([s for s in self.subscriptions.all() if s.is_active()])

    def matched_subscriptions_count(self, admitted_only: bool = False) -> int:
        return len(
            {
                subscription
                for subscription in self.subscriptions.all()
                if subscription.is_matched()
                and (not admitted_only or subscription.is_admitted())
            }
        )

    def single_subscriptions_with_preference_count(
        self, lead_or_follow, admitted_only: bool = False
    ) -> int:
        return len(
            {
                s
                for s in self.subscriptions.all()
                if s.is_single_with_preference(lead_or_follow)
                and (not admitted_only or s.is_admitted())
            }
        )

    @cached_property
    def get_free_places_count(self) -> int | None:
        return self.free_places_count()

    def free_places_count(self, queued_before: datetime | None = None) -> int | None:
        """
        Waiting couples hold a place so that later sign-ups cannot overtake them.
        queued_before: ignore the couples that signed up at or after this time.
        """
        # No maximum => free places is not defined
        if self.max_subscribers is None:
            return None

        admitted_subscriptions_count = len(
            [s for s in self.subscriptions.all() if s.is_admitted()]
        )
        matched_waiting_list_count = len(
            [
                s
                for s in self.subscriptions.all()
                if s.is_matched()
                and s.is_waiting_list()
                and (queued_before is None or s.date < queued_before)
            ]
        )

        total_count = (
            self.max_subscribers
            # users admitted
            - admitted_subscriptions_count
            # couples that might be blocking the queue
            - matched_waiting_list_count // 2
        )
        total_count = int(max(total_count, 0))
        return total_count

    def get_confirmed_count(self) -> int:
        return len([s for s in self.subscriptions.all() if s.is_accepted()])

    def get_matched_and_individual_counts(
        self, admitted_only: bool = False
    ) -> tuple[int, int, int, int]:
        matched_count = self.matched_subscriptions_count(admitted_only)
        leads_count = self.single_subscriptions_with_preference_count(
            LeadFollow.LEAD, admitted_only
        )
        follows_count = self.single_subscriptions_with_preference_count(
            LeadFollow.FOLLOW, admitted_only
        )
        no_preference_count = self.single_subscriptions_with_preference_count(
            LeadFollow.NO_PREFERENCE, admitted_only
        )

        return matched_count, leads_count, follows_count, no_preference_count

    def get_waiting_list_length(
        self,
        lead_follow=LeadFollow.NO_PREFERENCE,
        worst_case: bool = False,
        until_subscribe: Subscribe | None = None,
    ) -> int:
        waiting_list = sorted(
            (
                s
                for s in self.subscriptions.all()
                if s.is_waiting_list()
                and (until_subscribe is None or s.date <= until_subscribe.date)
            ),
            key=lambda s: s.date,
        )

        if not self.type.couple_course:
            # just return the total number of subscribes on the waitlist
            return len(waiting_list)

        # walk the waiting list assigning NO_PREFERENCE subscribes
        # to the shorter queue
        waiting_list_length = {
            LeadFollow.LEAD: 0,
            LeadFollow.FOLLOW: 0,
        }

        for subscription in waiting_list:
            if subscription.lead_follow in [LeadFollow.LEAD, LeadFollow.FOLLOW]:
                waiting_list_length[subscription.lead_follow] += 1
            else:
                if (
                    waiting_list_length[LeadFollow.LEAD]
                    > waiting_list_length[LeadFollow.FOLLOW]
                ):
                    waiting_list_length[LeadFollow.FOLLOW] += 1
                else:
                    waiting_list_length[LeadFollow.LEAD] += 1

        if worst_case:
            return max(waiting_list_length.values())

        if lead_follow == LeadFollow.NO_PREFERENCE:
            return max(min(waiting_list_length.values()), 1)

        return waiting_list_length[lead_follow]

    def _clear_free_places_cache(self) -> None:
        for name in (
            "get_free_places_count",
            "has_free_places_for_leaders",
            "has_free_places_for_followers",
        ):
            self.__dict__.pop(name, None)
        getattr(self, "_prefetched_objects_cache", {}).pop("subscriptions", None)

    def update_waiting_list(self):
        # resets the state of subscribes in the waiting list
        # so that they can move to NEW if any spot opened up
        waiting_list: list[Subscribe] = self.subscriptions.waiting_list().order_by(
            "date"
        )
        promoted_partner_ids = set()

        for s in waiting_list:
            if s.pk in promoted_partner_ids:
                continue
            # every promotion takes a place, so the free places must be recomputed
            self._clear_free_places_cache()
            if (
                not self.type.couple_course
                or s.matching_state not in MatchingState.MATCHED_STATES
            ):
                s.assign_state(queued_before=s.date)
                if s.state != SubscribeState.WAITING_LIST:
                    with reversion.create_revision():
                        s.save()
                        reversion.set_comment("Promoted from waiting list")

            else:
                # check that both the current subscribe
                # and the partner can leave the
                # waiting list, otherwise stop
                free_places = self.free_places_count(queued_before=s.date)
                if (free_places is None or free_places >= 2) and all(
                    self.has_free_places_for(role, queued_before=s.date)
                    for role in [LeadFollow.LEAD, LeadFollow.FOLLOW]
                ):
                    with reversion.create_revision():
                        s.state = SubscribeState.NEW
                        partner_s = s.get_partner_subscription()
                        if partner_s.state == SubscribeState.WAITING_LIST:
                            partner_s.state = SubscribeState.NEW
                        s.save()
                        partner_s.save()
                        promoted_partner_ids.add(partner_s.pk)

                        reversion.set_comment("Promoted from waiting list")

    def user_can_subscribe(self, user: User, partner_is_staff: bool = False) -> bool:
        # check whether an user can subscribe for a course
        # i.e. they haven't subscribed yet, or
        # they cancelled their subscription

        if self.cancelled:
            return False

        if (
            not self.is_subscription_allowed()
            and not user.is_staff
            and not partner_is_staff
        ):
            return False

        if (
            not self.is_active()
            and not self.is_user_eligible_for_early_signup(user)
            and not user.is_staff
            and not partner_is_staff
        ):
            return False

        if (
            self.subscriptions.filter(user=user)
            .exclude(state__in=SubscribeState.REJECTED_STATES)
            .exists()
        ):
            return False

        rejection_exists = self.subscriptions.filter(
            user=user, state__in=SubscribeState.REJECTED_STATES
        ).exists()
        from courses.models import Rejection

        latest_rejection = (
            Rejection.objects.filter(subscription__course=self, subscription__user=user)
            .order_by("pk")
            .last()
        )
        user_cancelled = (
            latest_rejection is not None
            and latest_rejection.reason == RejectionReason.USER_CANCELLED
        )

        return not (rejection_exists and not user_cancelled)

    def number_of_possible_couples(self) -> int:
        (
            matched_count,
            leads_count,
            follows_count,
            no_preference_count,
        ) = self.get_matched_and_individual_counts()

        smaller_set_size = min(leads_count, follows_count)
        larger_set_size = max(leads_count, follows_count)

        diff = larger_set_size - smaller_set_size

        if no_preference_count <= diff:
            return matched_count // 2 + smaller_set_size + no_preference_count

        remaining = no_preference_count - diff
        return matched_count // 2 + larger_set_size + remaining // 2

    def min_number_of_couples(self) -> int:
        return (self.min_subscribers + 1) // 2  # round up

    def has_enough_participants(self) -> bool:
        if self.min_subscribers is None:
            return True  # If there is no minimum number of subscribers, we always have enough participants

        if self.type.couple_course:
            return self.number_of_possible_couples() >= self.min_number_of_couples()

        return self.active_subscriptions_count() >= self.min_subscribers

    def participants_info_title(self) -> str:
        if self.active_subscriptions_count() == 0:
            return _("We did not receive any subscriptions yet.")

        if self.type.couple_course:
            (
                matched_count,
                leads_count,
                follows_count,
                no_preference_count,
            ) = self.get_matched_and_individual_counts(admitted_only=True)
            if (
                matched_count // 2 + leads_count + follows_count + no_preference_count
                == 1
            ):
                return _("Currently there is:")
            return _("Currently there are:")

        count = self.active_subscriptions_count()
        if count == 1:
            return _("We received one subscription so far.")
        return _("We received {} subscriptions so far.").format(count)

    def participants_info_list(self) -> list[str]:
        if not self.type.couple_course:
            return []

        (
            matched_count,
            leads_count,
            follows_count,
            no_preference_count,
        ) = self.get_matched_and_individual_counts(admitted_only=True)
        texts = []
        if matched_count:
            texts.append(
                _("One couple")
                if matched_count // 2 == 1
                else _("{} couples").format(matched_count // 2)
            )
        if follows_count:
            texts.append(
                _("One individual follower")
                if follows_count == 1
                else _("{} individual followers").format(follows_count)
            )
        if leads_count:
            texts.append(
                _("One individual leader")
                if leads_count == 1
                else _("{} individual leaders").format(leads_count)
            )
        if no_preference_count:
            texts.append(
                _("One person with no lead or follow preference")
                if no_preference_count == 1
                else _("{} people with no lead or follow preference").format(
                    no_preference_count
                )
            )
        return texts

    def not_enough_participants_info(self) -> str | None:
        if self.has_enough_participants():
            return None

        if self.type.couple_course:
            (
                _matched_count,
                leads_count,
                follows_count,
                no_preference_count,
            ) = self.get_matched_and_individual_counts()

            if leads_count + follows_count + no_preference_count > 0:
                num_couples = self.number_of_possible_couples()
                if num_couples == 1:
                    return _(
                        "With this one couple is possible in total, but at least {} couples are needed."
                    ).format(self.min_number_of_couples())
                return _(
                    "With this {} couples are possible in total, but at least {} couples are needed."
                ).format(num_couples, self.min_number_of_couples())

            return _("At least {} couples are needed.").format(
                self.min_number_of_couples()
            )

        people_needed = self.min_subscribers - self.active_subscriptions_count()
        if people_needed == 1:
            return _("At least one more person is needed")
        return _("At least {} more people are needed.").format(people_needed)

    def has_style(self, style_name, style_lookup: dict | None = None) -> bool:
        if style_name is None:
            return True

        if style_lookup is None:
            style_lookup = {s.pk: s for s in Style.objects.all()}

        for style in self.type.styles.all():
            node = style
            while node is not None:
                if node.name == style_name:
                    return True
                node = style_lookup.get(node.parent_style_id)

        return False

    @admin.display(description="D", boolean=True)
    def is_displayed(self) -> bool:
        return (
            self.offering.display and self.display
        )  # both must be true to be displayed

    @admin.display(description="A", boolean=True)
    def is_active(self) -> bool:
        return self.offering.active and self.active

    @admin.display(description="ES", boolean=True)
    def is_early_signup_enabled(self) -> bool:
        return self.offering.early_signup and self.early_signup

    def is_external(self) -> bool:
        return self.subscription_type == CourseSubscriptionType.EXTERNAL

    def is_open_class(self) -> bool:
        return self.subscription_type == CourseSubscriptionType.OPEN_CLASS

    def is_regular(self) -> bool:
        return self.subscription_type == CourseSubscriptionType.REGULAR

    @cached_property
    def rooms(self) -> list[Room]:
        # TODO: replace with query when updating Lesson model
        return list(
            set(
                ([self.room] if self.room else [])
                + [
                    l.room
                    for l in self.lesson_occurrences.all()
                    if l.room and l.room != self.room
                ]
            )
        )

    @cached_property
    def rooms_with_disclaimer(self) -> list[Room]:
        return [r for r in self.rooms if r.get_disclaimer()]

    def subscription_closed(self) -> bool:
        return self.is_regular() and not self.is_subscription_allowed()

    def is_subscription_allowed(self) -> bool:
        if not self.is_regular():
            return False

        return self.is_active() or self.is_early_signup_enabled()

    def follows_recently(self, previous: Course) -> bool:
        """
        Whether the previous course ends before this one starts,
        but not longer ago than the offering allows for early sign-up.
        """
        ends_before = previous.get_last_lesson_date() < self.get_first_lesson_date()
        return ends_before and self._is_recent(previous)

    def accompanies_or_follows_recently(self, previous: Course) -> bool:
        """Like follows_recently, but the two courses may also overlap."""
        has_started = previous.get_first_lesson_date() <= self.get_last_lesson_date()
        return has_started and self._is_recent(previous)

    def _is_recent(self, previous: Course) -> bool:
        gap = self.get_first_lesson_date() - previous.get_last_lesson_date()
        return gap < timedelta(days=self.offering.early_signup_max_days)

    def is_user_eligible_for_early_signup(self, user: User) -> bool:
        if not self.type.predecessors.exists():
            return False

        predecessor_subscribes = user.subscriptions.accepted().filter(
            course__type__in=self.type.predecessors.all()
        )

        return any(self.follows_recently(s.course) for s in predecessor_subscribes)

    def information_for_participants(self) -> str:
        return (
            TranslationUtils.get_text_with_language_fallback_or_empty(
                self.room, "information_for_participants"
            )
            + TranslationUtils.get_text_with_language_fallback_or_empty(
                self.type, "information_for_participants"
            )
            + TranslationUtils.get_text_with_language_fallback_or_empty(
                self, "information_for_participants_admin"
            )
            + TranslationUtils.get_text_with_language_fallback_or_empty(
                self, "information_for_participants_teachers"
            )
        )

    def get_description(self) -> str:
        return TranslationUtils.get_text_with_language_fallback_or_empty(
            self, "description"
        )

    def is_over(self) -> bool:
        course_end = self.get_last_lesson_end()
        if course_end is not None:
            return course_end < datetime.now(UTC)
        return self.get_last_lesson_date() < date.today()

    def is_over_since(self, days: int) -> bool:
        last_date = self.get_last_lesson_date() or self.get_period().date_to
        return last_date + timedelta(days=days) < date.today()

    def has_started_for(self, extra_time: timedelta = timedelta(days=7)) -> bool:
        return self.get_first_lesson_date() + extra_time < date.today()

    def has_started(self) -> bool:
        return self.has_started_for(extra_time=timedelta())

    def get_lessons(self) -> list[RegularLesson | IrregularLesson]:
        return list(self.regular_lessons.all()) + self.get_irregular_lessons()

    def get_irregular_lessons(self) -> list[IrregularLesson]:
        return [l for l in self.irregular_lessons.all() if not l.is_cancelled()]

    def update_lesson_occurrences(self) -> None:
        from courses.models import LessonOccurrence

        occurrences = self.get_lesson_occurrences()
        history = self._recorded_history(occurrences)
        occurrences = self._without_replaced(occurrences, history)
        for occurrence in occurrences:
            # create lesson occurrences if they don't exist
            lesson_occurrence, _ = LessonOccurrence.objects.get_or_create(
                course=self,
                start=occurrence.start,
                end=occurrence.end,
            )
            room = occurrence.room or self.room
            if lesson_occurrence.room != room:
                lesson_occurrence.room = room
                lesson_occurrence.save()

        # delete extra lesson occurrences if they don't exist anymore
        # get all lesson occurrences for the course
        course_lesson_occurrences = LessonOccurrence.objects.filter(
            course=self
        ).exclude(pk__in=[lesson.pk for lesson in history])
        for occurrence in occurrences:
            course_lesson_occurrences = course_lesson_occurrences.exclude(
                start=occurrence.start, end=occurrence.end
            )
        course_lesson_occurrences.delete()

    def _recorded_history(
        self, scheduled: list[LessonOccurrenceData]
    ) -> list[LessonOccurrence]:
        """
        Past lessons with attendance or teacher records which the schedule no longer
        contains, for example after the weekly time changed. They did take place.
        Dates that were cancelled or changed one by one are not kept.
        """
        from courses.models import LessonOccurrence, PeriodCancellation

        past = (
            LessonOccurrence.objects.filter(course=self, start__lte=timezone.now())
            .filter(Q(attendances__isnull=False) | Q(teachers__isnull=False))
            .distinct()
        )
        times = {(o.start, o.end) for o in scheduled}
        explicit = {
            exception.date
            for lesson in self.regular_lessons.all()
            for exception in lesson.exceptions.all()
        }
        if period := self.get_period():
            explicit |= set(
                PeriodCancellation.objects.filter(period=period).values_list(
                    "date", flat=True
                )
            )
        if self.room:
            explicit |= set(self.room.cancellations.values_list("date", flat=True))
        return [
            lesson
            for lesson in past
            if (lesson.start, lesson.end) not in times
            and timezone.localdate(lesson.start) not in explicit
        ]

    def _without_replaced(
        self,
        scheduled: list[LessonOccurrenceData],
        history: list[LessonOccurrence],
    ) -> list[LessonOccurrenceData]:
        """Don't add a second past lesson in a week whose old one is kept"""
        existing = set(self.lesson_occurrences.values_list("start", "end"))
        replaced = Counter(
            timezone.localdate(lesson.start).isocalendar()[:2] for lesson in history
        )
        now = timezone.now()
        result = []
        for occurrence in scheduled:
            week = timezone.localdate(occurrence.start).isocalendar()[:2]
            is_new = (occurrence.start, occurrence.end) not in existing
            if is_new and occurrence.start <= now and replaced[week] > 0:
                replaced[week] -= 1
                continue
            result.append(occurrence)
        return result

    def get_lesson_occurrences(self) -> list[LessonOccurrenceData]:
        return [
            occurrence
            for lesson in self.get_lessons()
            for occurrence in lesson.get_occurrences()
        ]

    def get_regular_lesson_occurrences(self) -> Iterable[LessonOccurrenceData]:
        return [
            occurrence
            for lesson in self.regular_lessons.all()
            for occurrence in lesson.get_occurrences()
        ]

    def get_all_regular_lesson_exceptions(self) -> list[RegularLessonException]:
        exceptions = []
        for regular_lesson in self.regular_lessons.all():
            exceptions += [
                e for e in regular_lesson.exceptions.all() if e.is_applicable()
            ]
        return exceptions

    def get_not_cancelled_regular_lesson_exceptions(
        self,
    ) -> list[RegularLessonException]:
        return [
            e
            for e in self.get_all_regular_lesson_exceptions()
            if not e.is_cancellation and not e.is_cancelled()
        ]

    def get_next_lesson_occurrence_by_date(
        self, lesson_date: date | None = None
    ) -> LessonOccurrenceData | None:
        if lesson_date is None:
            lesson_date = date.today()
        lesson_occurrences = self.get_lesson_occurrences()
        upcoming_occurrences = [
            occurrence
            for occurrence in lesson_occurrences
            if occurrence.start.date() >= lesson_date
        ]
        upcoming_occurrences.sort(key=lambda x: x.start)
        if upcoming_occurrences:
            return upcoming_occurrences[0]
        else:
            return None

    def get_lessons_as_strings(self) -> Iterable[str]:
        return map(str, self.get_lessons())

    def format_lessons(self) -> str:
        return " & ".join(self.get_lessons_as_strings())

    def get_cancellation_dates(self) -> list[date]:
        dates = set()
        for regular_lesson in self.regular_lessons.all():
            for exception in regular_lesson.exceptions.all():
                if exception.is_cancelled():
                    dates.add(exception.date)

        dates |= {c.date for c in self.room.cancellations.all()} if self.room else set()
        dates |= {c.date for c in self.get_period().cancellations.all()}

        weekdays = [Weekday.NUMBERS[r.weekday] for r in self.regular_lessons.all()]
        irregular_dates = [l.date for l in self.get_irregular_lessons()]

        def is_applicable(cancelled_date) -> bool:
            if (
                cancelled_date.weekday() not in weekdays
                and cancelled_date not in irregular_dates
            ):
                return False

            period = self.get_period()
            return period.date_from <= cancelled_date <= period.date_to

        return sorted(
            [d for d in dates if is_applicable(d) and d not in irregular_dates]
        )

    def format_cancellations(self) -> str:
        dates = [d.strftime("%d.%m.%Y") for d in self.get_cancellation_dates()]
        return " / ".join(dates)

    format_cancellations.short_description = "Cancellations"

    def get_first_regular_lesson(self) -> RegularLesson | None:
        if self.regular_lessons.exists():
            return self.regular_lessons.all()[0]
        else:
            return None

    @cached_property
    def first_lesson(self) -> LessonOccurrence | None:
        occurrences = list(self.lesson_occurrences.all())
        return occurrences[0] if occurrences else None

    def get_first_lesson_start(self) -> datetime | None:
        first_lesson = self.first_lesson
        return first_lesson.start if first_lesson else None

    def get_first_lesson_date(self) -> date:
        start = self.get_first_lesson_start()
        return start.date() if start else self.get_period().date_from

    def get_last_lesson_end(self) -> datetime | None:
        occurrences = list(self.lesson_occurrences.all())
        return occurrences[-1].end if occurrences else None

    def get_last_lesson_date(self) -> date:
        end = self.get_last_lesson_end()
        return end.date() if end else self.get_period().date_to

    def get_first_regular_lesson_start(self) -> datetime | None:
        first = optional_min(self.get_regular_lesson_occurrences())
        return first.start if first else None

    def get_first_regular_lesson_date(self) -> date | None:
        start = self.get_first_regular_lesson_start()
        return start.date() if start else None

    def get_last_regular_lesson_end(self) -> datetime | None:
        last = optional_max(self.get_regular_lesson_occurrences())
        return last.end if last else None

    def get_last_regular_lesson_date(self) -> date | None:
        end = self.get_last_regular_lesson_end()
        return end.date() if end else None

    def get_main_weekday(self) -> str | None:
        """Returns the main weekday of the course: the weekday of the regular lessons,
        otherwise the most frequent weekday of the irregular lessons.
        Returns None if the regular lessons are on several weekdays, there are no lessons
        or no single most frequent weekday"""
        regular_weekdays = {l.get_weekday_number() for l in self.regular_lessons.all()}
        if len(regular_weekdays) > 1:
            return None
        if regular_weekdays:
            return Weekday.NUMBER_2_SLUG[regular_weekdays.pop()]

        most_common = Counter(
            lesson.date.weekday() for lesson in self.get_irregular_lessons()
        ).most_common(2)
        if not most_common or (
            len(most_common) == 2 and most_common[0][1] == most_common[1][1]
        ):
            return None
        return Weekday.NUMBER_2_SLUG[most_common[0][0]]

    def get_teachers_welcomed(self) -> bool:
        teaches = list(self.teaching.all())
        if not teaches:
            return False
        return all(t.welcomed for t in teaches)

    get_teachers_welcomed.short_description = "Teachers welcomed"
    get_teachers_welcomed.boolean = True

    def get_total_time(self) -> timedelta:
        return sum([l.duration() for l in self.lesson_occurrences.all()], timedelta())

    def get_total_hours(self) -> Decimal:
        hour = timedelta(hours=1)
        return Decimal(
            f"{self.get_total_time().total_seconds() / hour.total_seconds():.2f}"
        )

    def copy(self, offering: Offering, course_type: CourseType | None = None) -> Course:
        """
        Creates an inactive copy of this course in the given offering, leaving out
        everything that depends on dates: the copy uses the offering's period and
        gets the regular lessons without their exceptions, but no irregular lessons.
        """
        course_type = course_type or self.type

        # fresh instance, so no prefetched relations of this course are carried over
        course_copy = Course.objects.get(pk=self.pk)
        course_copy.pk = None
        course_copy.id = None
        course_copy._state.adding = True

        course_copy.offering = offering
        course_copy.period = None
        course_copy.type = course_type
        if course_type != self.type:
            course_copy.name = self.name.replace(self.type.title, course_type.title)
        course_copy.active = False
        # cancelling hides a course, but the copy is offered again
        course_copy.display = self.display or self.cancelled
        course_copy.cancelled = False
        course_copy.completed = False
        # the course type might have changed, keep the copy valid (see clean())
        course_copy.early_signup = (
            self.early_signup and course_type.predecessors.exists()
        )
        course_copy.partner_required_at_signup = (
            self.partner_required_at_signup and course_type.couple_course
        )

        # information for participants is addressed to the current participants
        for translation in self.translations.all():
            course_copy.set_current_language(translation.language_code)
            course_copy.description = translation.description

        course_copy.save()

        for lesson in self.regular_lessons.all():
            course_copy.regular_lessons.create(
                weekday=lesson.weekday,
                time_from=lesson.time_from,
                time_to=lesson.time_to,
            )

        for teach in self.teaching.all():
            course_copy.teaching.create(
                teacher_id=teach.teacher_id, hourly_wage=teach.hourly_wage
            )

        return course_copy

    class Meta:
        ordering = ["offering", "name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.offering})"

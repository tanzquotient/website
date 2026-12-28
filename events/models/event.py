from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import (
    PROTECT,
    SET_NULL,
    BooleanField,
    CharField,
    DateField,
    DecimalField,
    ForeignKey,
    IntegerField,
    ManyToManyField,
    TimeField,
)
from django.template.defaultfilters import date as format_date
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django_resized import ResizedImageField
from djangocms_text.fields import HTMLField
from parler.managers import TranslatableManager
from parler.models import TranslatableModel, TranslatedFields

from courses.models import Room
from courses.services import format_prices
from utils import TranslationUtils

from .. import managers
from .event_registration import EventRegistration


class Event(TranslatableModel):
    date = DateField()
    time_from = TimeField(blank=True, null=True)
    date_to = DateField(
        blank=True, null=True, help_text="If start and end are on different days"
    )
    time_to = TimeField(blank=True, null=True)
    cancelled = BooleanField(default=False)
    category = ForeignKey(
        "EventCategory",
        related_name="events",
        blank=True,
        null=True,
        on_delete=SET_NULL,
    )
    room = ForeignKey(
        Room, related_name="events", blank=True, null=True, on_delete=PROTECT
    )
    price_with_legi = DecimalField(
        blank=True,
        null=True,
        decimal_places=2,
        max_digits=6,
        help_text="Leave this empty for free entrance",
    )
    price_without_legi = DecimalField(
        blank=True,
        null=True,
        decimal_places=2,
        max_digits=6,
        help_text="Leave this empty for free entrance",
    )
    special = BooleanField(
        blank=True,
        default=False,
        help_text="If this is a special event that should be emphasized on the website",
    )
    display = BooleanField(
        default=True,
        help_text="Defines if this event should be displayed on the website.",
    )
    published = BooleanField(
        default=True,
        help_text="Defines if this event's page can be viewed. Unpublished events "
        "are only visible to staff who can view events.",
    )
    image = ResizedImageField(
        blank=True,
        null=True,
        size=[720, 405],
        crop=["middle", "center"],
        quality=75,
        help_text="Advertising image for this event. Will be center cropped and rescaled to 720x405px (16:9) upon upload.",
    )
    registration_enabled = BooleanField(
        default=False,
        help_text="Gives participants of the event the possibility to register",
    )
    show_category_description = BooleanField(
        default=True,
        help_text="If the category description should be shown on the event detail page.",
    )
    max_participants = IntegerField(
        blank=True,
        null=True,
        help_text="Defines how many people can register. Leave empty for unlimited number.",
    )
    responsible = ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="resposible_for_events",
        help_text="One or more people resposible for this event "
        "(e.g. organzier, teachers, DJ,...). Is used for room access code visibility.",
    )

    translations = TranslatedFields(
        description=HTMLField(blank=True, null=True, verbose_name="[TR] Description"),
        name=CharField(
            max_length=255,
            blank=False,
            verbose_name="[TR] The name of this event (e.g. 'Open Dancing')",
        ),
        price_special=CharField(
            max_length=255,
            blank=True,
            null=True,
            verbose_name="[TR] Set this only if you want a different price schema.",
        ),
    )

    objects = TranslatableManager()
    displayed_events = managers.DisplayedEventManager()
    special_events = managers.SpecialEventManager()

    def format_prices(self) -> str:
        return format_prices(
            self.price_with_legi, self.price_without_legi, self.get_price_special()
        )

    def format_duration(self) -> str:
        date_from = self.date
        date_to = self.date_to if self.date_to else self.date

        date_now = datetime.now()
        date_now_year = date_now.year

        format_date_without_year = (
            date_from.year == date_to.year and date_from.year == date_now_year
        )
        date_format = "D, d. N" if format_date_without_year else "D, d. N Y"

        date_from_formatted = format_date(date_from, date_format)
        time_from_formatted = self.time_from.strftime("%H:%M") if self.time_from else ""
        date_to_formatted = format_date(date_to, date_format)
        time_to_formatted = self.time_to.strftime("%H:%M") if self.time_to else ""

        if date_from == date_to:
            if self.time_from and self.time_to:
                return f"{date_from_formatted}, {time_from_formatted} - {time_to_formatted}"
            if self.time_from:
                return f"{date_from_formatted}, {_('from')} {time_from_formatted}"
            return date_from_formatted

        if self.time_from and self.time_to:
            return f"{date_from_formatted} {time_from_formatted} - {date_to_formatted} {time_to_formatted}"

        return f"{date_from_formatted} - {date_to_formatted}"

    def get_name(self) -> str:
        return TranslationUtils.get_text_with_language_fallback(self, "name")

    def get_description(self) -> str:
        return TranslationUtils.get_text_with_language_fallback(self, "description")

    def get_price_special(self) -> str:
        return TranslationUtils.get_text_with_language_fallback(self, "price_special")

    def free_spots(self) -> int | None:
        if self.max_participants is None:
            return None
        else:
            return max(0, self.max_participants - self.registrations.count())

    def fully_booked(self) -> bool:
        if self.max_participants is None:
            return False  # There is no limit => Can not be fully booked
        return self.free_spots() <= 0

    def is_registered(self, user) -> bool:
        return (
            user is not None
            and not user.is_anonymous
            and EventRegistration.objects.filter(user=user, event=self).exists()
        )

    def get_responsible(self) -> list:
        return list(self.responsible.all())

    def get_participants(self) -> set:
        return {r.user for r in self.registrations.all()}

    def registration_possible(self) -> bool:
        return (
            self.registration_enabled
            and not self.is_over()
            and not self.is_cancelled()
            and not self.fully_booked()
        )

    def is_over(self) -> bool:
        return (self.date_to or self.date) < timezone.localdate()

    def detail_url(self) -> str:
        return reverse("events:detail", kwargs={"event_id": self.id})

    def is_cancelled(self) -> str:
        return self.cancelled or (
            self.room is not None and self.room.is_cancelled(self.date)
        )

    @staticmethod
    def user_can_view_unpublished(user) -> bool:
        return (
            bool(user)
            and user.is_authenticated
            and user.is_staff
            and user.has_perm("events.view_event")
        )

    def can_be_viewed_by(self, user) -> bool:
        return self.published or Event.user_can_view_unpublished(user)

    @property
    def start(self) -> datetime:
        return datetime.combine(
            date=self.date,
            time=self.time_from or time(),
            tzinfo=ZoneInfo("Europe/Zurich"),
        )

    @property
    def end(self) -> datetime:
        return datetime.combine(
            date=self.date_to or self.date,
            time=self.time_to or time(hour=23, minute=59, second=59),
            tzinfo=ZoneInfo("Europe/Zurich"),
        )

    def __str__(self) -> str:
        return f"{self.get_name()} ({self.date.strftime('%d.%m.%Y')})"

    class Meta:
        ordering = ["-date", "-time_from"]

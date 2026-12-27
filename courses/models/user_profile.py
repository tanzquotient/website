import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth import user_logged_in
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models import (
    CASCADE,
    PROTECT,
    SET_NULL,
    BooleanField,
    CharField,
    DateField,
    DecimalField,
    DurationField,
    ExpressionWrapper,
    F,
    IntegerField,
    Model,
    OneToOneField,
    Sum,
)
from django.dispatch import receiver
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django_countries.data import COUNTRIES
from django_resized import ResizedImageField
from djangocms_text.fields import HTMLField

from courses import managers

from . import (
    Address,
    BankAccount,
    Course,
    CourseType,
    LessonOccurrence,
    Residence,
    StudentStatus,
    Subscribe,
    SubscribeState,
    Teach,
)


def upload_path(_, filename) -> str:
    extension = filename.split(".")[-1]
    return f"profile_pictures/{uuid.uuid4()}.{extension}"


# A student status verified with Switch edu-ID is valid this long, and can be
# renewed (with a reminder email) during the last EDU_ID_RENEWAL_WINDOW of it.
EDU_ID_STUDENT_VALIDITY = timedelta(days=180)
EDU_ID_RENEWAL_WINDOW = timedelta(days=30)


class UserProfile(Model):
    user = OneToOneField(
        User, primary_key=True, related_name="profile", on_delete=CASCADE
    )
    user.help_text = "The user which is matched to this user profile."

    language = CharField(max_length=10, blank=False, default="en")

    legi = CharField(max_length=16, blank=True, null=True)
    gender = CharField(max_length=64, blank=True, null=True)

    address = OneToOneField(
        to=Address,
        related_name="user_profiles",
        blank=True,
        null=True,
        on_delete=PROTECT,
    )
    phone_number = CharField(max_length=255, blank=True, null=True)
    student_validity = DateField(
        blank=True, null=True, help_text="Last date of validity of student status."
    )
    student_status = CharField(
        max_length=10,
        choices=StudentStatus.CHOICES,
        blank=False,
        null=False,
        default=StudentStatus.NO,
    )
    body_height = IntegerField(blank=True, null=True)
    body_height.help_text = "The user's body height in cm."
    newsletter = BooleanField(default=True)
    get_involved = BooleanField(default=False)
    get_involved.help_text = (
        "If this user is interested to get involved with our organisation."
    )
    personal_data_sharing = BooleanField(
        help_text=_(
            "If True, the user agrees to share personal data with the partner "
            "in couple courses."
        ),
        default=False,
    )

    display_name = CharField(
        max_length=30,
        blank=True,
        null=True,
        help_text=(
            "Displayed name. Only available for teachers. "
            "If not set, will fall back to full name."
        ),
    )
    picture = ResizedImageField(
        null=True,
        blank=True,
        size=[512, 512],
        crop=["middle", "center"],
        quality=75,
        upload_to=upload_path,
        help_text=_(
            "Profile picture. Only available to teachers and board members. Will be center cropped and rescaled to 512x512px upon upload."
        ),
    )
    about_me = HTMLField(blank=True, null=True)

    birthdate = DateField(blank=True, null=True)
    nationality = CharField(
        max_length=2,
        choices=[("", "Select country")] + list(COUNTRIES.items()),
        blank=True,
        null=True,
    )
    residence_permit = CharField(
        max_length=30, choices=Residence.CHOICES, blank=True, null=True
    )
    ahv_number = CharField(max_length=255, blank=True, null=True)
    zemis_number = CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Every registered foreigner in switzerland gets a ZEMIS number.",
    )
    bank_account = OneToOneField(
        BankAccount,
        related_name="user_profile",
        blank=True,
        null=True,
        on_delete=SET_NULL,
    )
    fixed_hourly_wage = DecimalField(
        decimal_places=2,
        max_digits=6,
        blank=True,
        null=True,
        help_text="Only set this value if there is a special agreement.",
    )

    objects = managers.UserProfileManager()

    def clean(self):
        if (
            self.display_name
            and UserProfile.objects.exclude(user=self.user)
            .filter(display_name=self.display_name)
            .exists()
        ):
            raise ValidationError(
                {
                    "display_name": _(
                        "This display name is already in use. Please choose a different one."
                    )
                }
            )

    @staticmethod
    @receiver(user_logged_in)
    def set_language(**kwargs) -> None:
        user = kwargs["user"]
        lang_code = kwargs["request"].LANGUAGE_CODE
        try:
            user.profile.language = lang_code
            user.profile.save()
        except UserProfile.DoesNotExist:
            pass

    ###########
    # General #
    ###########

    def get_display_name(self) -> str:
        if not self.display_name or not self.is_teacher():
            return self.user.get_full_name()
        return self.display_name

    def is_teacher(self) -> bool:
        return bool(self.user.teaching_courses.all())

    def is_student(self) -> bool:
        if self.uses_edu_id_student_status():
            return bool(
                self.student_validity and self.student_validity >= timezone.localdate()
            )
        return bool(self.student_status in StudentStatus.STUDENTS and self.legi)

    def is_board_member(self) -> bool:
        return self.user.functions.count() > 0

    #################
    # Subscriptions #
    #################

    @cached_property
    def subscriptions(self) -> Iterable[Subscribe]:
        return self.user.subscriptions.order_by("-date").all()

    def subscriptions_with_overdue_payment(self) -> Iterable[Subscribe]:
        return [
            subscription
            for subscription in self.subscriptions
            if subscription.is_payment_overdue()
        ]

    def unpaid_subscriptions(self) -> Iterable[Subscribe]:
        return [
            subscription
            for subscription in self.subscriptions
            if subscription.state in SubscribeState.TO_PAY_STATES
        ]

    def get_subscribed_courses(self) -> Iterable[Course]:
        return [s.course for s in self.subscriptions]

    def get_admitted_subscribed_course_ids(self) -> list[int]:
        return [s.course_id for s in self.subscriptions if s.is_admitted()]

    def get_waiting_list_course_ids(self) -> list[int]:
        return [
            s.course_id
            for s in self.subscriptions
            if s.state == SubscribeState.WAITING_LIST
        ]

    def get_student_status(self) -> str:
        return StudentStatus.TEXT[self.student_status]

    def get_residence_permit(self) -> str:
        return Residence.PERMITS[self.residence_permit]

    def get_nationality(self) -> str:
        return COUNTRIES[self.nationality]

    def is_complete(self) -> bool:
        return not self.missing_values()

    def missing_values(self) -> Iterable[str]:
        if self.is_teacher():
            missing = []
            if not self.birthdate:
                missing.append("birth date")
            if not self.residence_permit:
                missing.append("residence permit")
            if not self.ahv_number:
                missing.append("AHV number")
            # Every registered foreigner in switzerland gets a ZEMIS number,
            # thus applicable for everyone except swiss
            # and non-registered people (e.g. short term stay withoutt need for visa)
            if not self.zemis_number and self.residence_permit not in ["SWISS", "<NO>"]:
                missing.append("ZEMIS number")
            if not self.bank_account:
                missing.append("bank account")

            return missing
        return []

    ############
    # Teachers #
    ############

    def is_substitute_teacher(self) -> bool:
        return not self.is_teacher() and bool(self.user.lesson_occurrences.all())

    def get_hourly_wage(self, until: datetime | str = "now") -> Decimal:
        # If a teacher has a fixed wage, return it
        if self.fixed_hourly_wage is not None:
            return self.fixed_hourly_wage

        total_hours = self.total_hours_taught(until=until)
        if total_hours >= 400:
            return Decimal(40)
        if total_hours >= 200:
            return Decimal(35)
        return Decimal(30)

    # At least one course ends in the future
    def is_current_teacher(self) -> bool:
        for teaching in self.user.teaching_courses.all():
            last_date = teaching.course.get_last_lesson_date()
            if last_date is not None and last_date >= date.today():
                return True

        return False

    @cached_property
    def teaching_since(self) -> date | None:
        if not self.is_teacher():
            return None

        taught = self.courses_taught()
        course_ids = [t.course_id for t in taught]
        if not course_ids:
            return None

        first_lesson_occurrence = (
            LessonOccurrence.objects.filter(course_id__in=course_ids)
            .order_by("start")
            .first()
        )
        if first_lesson_occurrence:
            return first_lesson_occurrence.start.date()

        return None

    def courses_taught_count(self) -> int:
        return len(self.courses_taught())

    def total_hours_taught(self, until: datetime | str = "now") -> Decimal:
        if until == "now":
            until = timezone.localtime(timezone.now())

        total_duration = (
            self.user.lesson_occurrences.filter(end__lt=until)
            .annotate(
                duration=ExpressionWrapper(
                    F("end") - F("start"), output_field=DurationField()
                )
            )
            .aggregate(total=Sum("duration"))["total"]
        )

        if total_duration is None:
            return Decimal(0)

        hours = total_duration.total_seconds() / 3600
        return Decimal(round(hours, 2))

    def courses_taught(self) -> set[Teach]:
        return {
            teaching
            for teaching in self.user.teaching_courses.all()
            if not teaching.course.is_external()
            and not teaching.course.cancelled
            and teaching.course.is_over()
        }

    def get_styles_of_teacher(self) -> set[CourseType]:
        if not self.is_teacher():
            return set()

        styles = set()
        for teaching in self.user.teaching_courses.all():
            styles.update(set(teaching.course.type.styles.all()))

        return styles

    def get_current_teaching_courses(self) -> Iterable[Course]:
        courses = [
            t.course
            for t in self.user.teaching_courses.all()
            if not t.course.is_over_since(days=30)
        ]
        courses.sort(key=Course.get_first_lesson_date)
        return courses

    def get_current_teaching_courses_as_substitute(self) -> Iterable[Course]:
        courses = [
            lesson_occurrence.course
            for lesson_occurrence in self.user.lesson_occurrences.all()
            if not lesson_occurrence.course.is_over_since(days=30)
        ]
        # remove duplicates
        courses = list(dict.fromkeys(courses))
        # remove courses as main teacher
        courses = list(set(courses) - set(self.get_current_teaching_courses()))
        courses.sort(key=Course.get_first_lesson_date)
        return courses

    def get_all_current_teaching_courses(self) -> Iterable[Course]:
        courses = (
            self.get_current_teaching_courses()
            + self.get_current_teaching_courses_as_substitute()
        )
        today = date.today()
        courses.sort(
            key=lambda c: (
                1 if c.is_over() else 0,
                today - c.get_first_lesson_date(),
                c.type.title,
            )
        )
        return courses

    #################
    # Switch edu-ID #
    #################

    def uses_edu_id_student_status(self) -> bool:
        """Whether the student status comes from Switch edu-ID instead of the legi.

        TODO: the edu-ID student status is a staff-only pilot. To roll it out,
        return True here and drop the is_staff filter in
        courses.services.student_status.
        """
        return self.user.is_staff

    def has_edu_id(self) -> bool:
        return hasattr(self, "switch_data")

    def renew_student_validity(self) -> None:
        self.student_validity = timezone.localdate() + EDU_ID_STUDENT_VALIDITY
        self.save(update_fields=["student_validity"])

    def student_validity_expiring_soon(self) -> bool:
        if not self.student_validity:
            return False
        today = timezone.localdate()
        return today <= self.student_validity <= today + EDU_ID_RENEWAL_WINDOW

    def get_first_name_and_initials_last_name(self) -> str:
        first = self.user.first_name
        last = self.user.last_name
        parts = [p for p in last.replace("-", " ").split()]
        initials = " ".join([p[0].upper() + "." for p in parts])
        return f"{first} {initials}"

    class Meta:
        permissions = (
            ("access_counterpayment", "Can access counter payment"),
            ("view_teacher_salaries", "Can view teacher salaries"),
            ("view_finance_data", "Can view finance data"),
        )

    def __str__(self) -> str:
        return f"{self.user.get_full_name()}"

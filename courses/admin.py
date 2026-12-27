# Register your models here.
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.contrib.admin import ModelAdmin
from django.contrib.admin.views.main import ChangeList
from django.db.models import Exists, OuterRef, Prefetch
from django.utils import timezone
from django.utils.html import format_html_join, mark_safe
from django_countries.fields import CountryField
from parler.admin import TranslatableAdmin
from parler.forms import TranslatableModelForm
from parler.widgets import SortedSelect
from post_office.models import STATUS
from reversion.admin import VersionAdmin
from reversion.models import Version

from payment.models import PaymentReminder, SubscriptionPayment
from payment.permissions import can_view_finance_data
from courses.admin_forms.voucher_admin_form import VoucherAdminForm
from courses.filters import *
from groups.admin.tq_user_admin import UserFullNameAdminMixin
from utils import HTMLUtils, TranslationUtils

from .models import Address, CourseTypeRecommendation, Room, StudentValidityGrant


class RoomAdminForm(TranslatableModelForm):
    address_street = forms.CharField(required=False, label="Street")
    address_plz = forms.IntegerField(required=False, label="PLZ")
    address_city = forms.CharField(required=False, label="City")
    address_country = CountryField().formfield(required=False, label="Country")

    class Meta:
        model = Room
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        addr = None
        if self.instance and getattr(self.instance, "address", None):
            addr = self.instance.address
        # populate initial address fields if present
        if addr:
            self.fields["address_street"].initial = addr.street
            self.fields["address_plz"].initial = addr.plz
            self.fields["address_city"].initial = addr.city
            self.fields["address_country"].initial = getattr(addr, "country", None)

    def clean(self):
        cleaned_data = super().clean()
        if any(name.startswith("address_") for name in self.changed_data):
            for name in ("address_street", "address_plz", "address_city"):
                if cleaned_data.get(name) in (None, "") and name not in self.errors:
                    self.add_error(name, "Needed for a complete address.")
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)

        street = self.cleaned_data.get("address_street")
        plz = self.cleaned_data.get("address_plz")
        city = self.cleaned_data.get("address_city")
        country = self.cleaned_data.get("address_country")

        if street or plz or city or country:
            # update existing address or create a new one
            addr = getattr(instance, "address", None)
            if addr is None:
                addr = Address()
            if street:
                addr.street = street
            if plz is not None:
                addr.plz = plz
            if city:
                addr.city = city
            if country:
                addr.country = country
            addr.save()
            instance.address = addr

        if commit:
            instance.save()
            self.save_m2m()

        return instance


class LessonDetailsRoomForm(forms.ModelForm):
    # choose the room directly instead of selecting one of all existing lesson
    # details, which are only labelled by their room (each room listed many times)
    room = forms.ModelChoiceField(
        queryset=Room.objects.all(),
        required=False,
        help_text="Only set, if different from the course's room",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.lesson_details:
            self.fields["room"].initial = self.instance.lesson_details.room

    def save(self, commit=True):
        instance = super().save(commit=False)

        room = self.cleaned_data.get("room")
        details = instance.lesson_details
        if details is None:
            if room:
                instance.lesson_details = LessonDetails.objects.create(room=room)
        elif details.room != room:
            details.room = room
            details.save()

        if commit:
            instance.save()
            self.save_m2m()

        return instance


def remove_related_buttons(formfield):
    # these records are managed on their own pages, a stray click next to
    # the dropdown should not create, change or delete one
    formfield.widget.can_add_related = False
    formfield.widget.can_change_related = False
    formfield.widget.can_delete_related = False


def keep_period_unedited(formfield):
    # editing a period changes the lesson dates of everything that uses it
    formfield.widget.can_change_related = False


@admin.register(Offering)
class OfferingAdmin(TranslatableAdmin):
    list_display = (
        "name",
        "period",
        "display",
        "active",
        "early_signup",
        "preview",
        "survey",
    )

    actions = [
        display,
        undisplay,
        activate,
        deactivate,
        enable_early_signup,
        disable_early_signup,
        copy_offering_courses,
        offering_emaillist,
        export_teacher_payment_information_csv,
        export_teacher_payment_information_excel,
    ]

    fieldsets = [
        (
            "Information",
            {
                "fields": [
                    "name",
                    "title",
                    "period",
                    "type",
                ]
            },
        ),
        (
            "Visibility",
            {
                "fields": [
                    "display",
                    "active",
                    "early_signup",
                    "early_signup_max_days",
                    "preview",
                    "group_into_sections",
                    "limit_courses_per_section",
                    "order",
                ]
            },
        ),
        ("Automatic survey", {"fields": ["survey"]}),
    ]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("period", "survey")

    def has_view_subscriptions_permission(self, request):
        return request.user.has_perm("courses.view_subscribe")

    def has_teacher_payments_permission(self, request):
        return can_view_finance_data(request.user)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "period":
            keep_period_unedited(formfield)
        elif db_field.name == "survey":
            remove_related_buttons(formfield)
        return formfield


class TeachInlineForCourse(UserFullNameAdminMixin, admin.TabularInline):
    model = Teach
    extra = 2
    fk_name = "course"

    raw_id_fields = ("teacher",)
    autocomplete_fields = ["teacher"]


class IrregularLessonInline(admin.TabularInline):
    model = IrregularLesson
    form = LessonDetailsRoomForm
    exclude = ("lesson_details",)
    extra = 0


class RegularLessonInline(admin.TabularInline):
    model = RegularLesson
    extra = 0
    show_change_link = True


class RegularLessonExceptionInline(admin.TabularInline):
    model = RegularLessonException
    form = LessonDetailsRoomForm
    exclude = ("lesson_details",)
    extra = 0


def is_past_period(period) -> bool:
    # changing its dates or cancellations would delete lessons that took place,
    # together with their teacher and attendance records
    return period is not None and period.date_to < timezone.localdate()


def is_past_cancellation(cancellation) -> bool:
    # like past periods: changing it would rewrite which lessons took place
    return (
        cancellation is not None
        and cancellation.pk is not None
        and cancellation.date < timezone.localdate()
    )


class PeriodCancellationInline(admin.TabularInline):
    model = PeriodCancellation
    extra = 2

    def has_add_permission(self, request, obj=None):
        return not is_past_period(obj) and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return not is_past_period(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return not is_past_period(obj) and super().has_delete_permission(request, obj)


class RoomCancellationForm(forms.ModelForm):
    def clean_date(self):
        date = self.cleaned_data["date"]
        if "date" in self.changed_data and date < timezone.localdate():
            raise forms.ValidationError(
                "Lessons in the past cannot be cancelled anymore."
            )
        return date


class RoomCancellationFormSet(forms.BaseInlineFormSet):
    # inline permissions apply to all rows, so past rows are locked one by one
    def add_fields(self, form, index):
        super().add_fields(form, index)
        if is_past_cancellation(form.instance):
            for name in ("name", "date", "DELETE"):
                if name in form.fields:
                    form.fields[name].disabled = True


class RoomCancellationInline(admin.TabularInline):
    model = RoomCancellation
    form = RoomCancellationForm
    formset = RoomCancellationFormSet
    extra = 2

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(date__gte=timezone.now().date() - timedelta(days=90))
        )


class RoomAccessCodeInline(admin.TabularInline):
    model = RoomAccessCode
    extra = 2
    readonly_fields = ["reveal_log_link"]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .filter(valid_until__gte=timezone.now().date() - timedelta(days=90))
        )

    def reveal_log_link(self, obj):
        if not obj.pk:
            return "—"
        url = (
            reverse("admin:courses_roomaccesscodeview_changelist")
            + f"?access_code__id__exact={obj.pk}"
        )
        count = obj.views.count()
        return mark_safe(f'<a href="{url}">{count} reveal(s)</a>')

    reveal_log_link.short_description = "Reveal log"


@admin.register(RoomAccessCodeView)
class RoomAccessCodeViewAdmin(admin.ModelAdmin):
    list_display = ["viewed_at", "user", "access_code"]
    readonly_fields = ["user", "access_code", "viewed_at"]
    ordering = ["-viewed_at"]
    show_full_result_count = False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user", "access_code__room")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RegularLesson)
class RegularLessonAdmin(admin.ModelAdmin):
    list_display = ["course", "weekday", "time_from", "time_to"]
    inlines = (RegularLessonExceptionInline,)
    # read-only: a select of all courses is very slow to render, and moving a
    # lesson would leave the old course's lesson occurrences outdated
    readonly_fields = ("course",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("course__offering")

    # this admin only exists to edit exceptions, reached through the change link
    # in the course admin, which is also where regular lessons are added
    def has_add_permission(self, request):
        return False

    def has_module_permission(self, request):
        return False


@admin.register(Course)
class CourseAdmin(TranslatableAdmin):
    list_display = (
        "name",
        "type",
        "format_lessons_for_admin",
        "room",
        "is_displayed",
        "is_active",
        "is_early_signup_enabled",
        "opens_soon",
        "is_cancelled",
        "is_evaluated",
        "are_teachers_welcomed",
        "is_partner_required_at_signup",
        "subscription_type",
        "offering",
        "get_period",
        "format_cancellations",
        "price",
        "num_lessons",
        "total_hours",
        "format_teachers",
        "has_description_in_all_languages",
    )
    list_filter = (
        "offering",
        "subscription_type",
        "display",
        "active",
        "opens_soon",
        "completed",
        "partner_required_at_signup",
    )
    readonly_fields = ["completed"]
    search_fields = [
        "name",
        "type__translations__title",
    ]
    inlines = (
        RegularLessonInline,
        IrregularLessonInline,
        TeachInlineForCourse,
    )
    widgets = {"type": SortedSelect}
    show_full_result_count = False

    model = Course

    fieldsets = [
        (
            "What?",
            {
                "fields": [
                    "name",
                    "type",
                    "partner_required_at_signup",
                    "subscription_type",
                    "min_subscribers",
                    "max_subscribers",
                    "experience_mandatory",
                    "description",
                    "information_for_participants_admin",
                    "information_for_participants_teachers",
                    "external_url",
                    "partner",
                ]
            },
        ),
        ("When?", {"fields": ["offering", "period"]}),
        ("Where?", {"fields": ["room"]}),
        (
            "Billing",
            {
                "fields": [
                    "price_with_legi",
                    "price_without_legi",
                    "price_special",
                    "payrexx_enabled",
                ]
            },
        ),
        (
            "Admin",
            {
                "fields": [
                    "display",
                    "active",
                    "cancelled",
                    "completed",
                    "early_signup",
                    "opens_soon",
                ]
            },
        ),
    ]

    actions = [
        display,
        undisplay,
        activate,
        deactivate,
        mark_opens_soon,
        unmark_opens_soon,
        enable_early_signup,
        disable_early_signup,
        cancel,
        welcome_teachers,
        copy_courses,
        export_confirmed_subscriptions,
        send_course_email,
    ]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("type", "room", "offering", "offering__period", "period")
            .prefetch_related(
                Prefetch(
                    "teaching",
                    queryset=Teach.objects.select_related("teacher__profile").annotate(
                        has_sent_welcome=Exists(
                            TeacherWelcome.objects.filter(
                                teach=OuterRef("pk"), mail__status=STATUS.sent
                            )
                        )
                    ),
                ),
                "type__translations",
                "translations",
                "regular_lessons__exceptions",
                "irregular_lessons",
                "lesson_occurrences",
                "room__cancellations",
                "period__cancellations",
                "offering__period__cancellations",
                "survey_instances",
            )
        )

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ("type", "partner", "offering", "room"):
            remove_related_buttons(formfield)
        elif db_field.name == "period":
            keep_period_unedited(formfield)
        return formfield

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # their labels are translated, which is one query per option otherwise
        if db_field.name in ("type", "partner"):
            kwargs["queryset"] = (
                db_field.related_model._default_manager.prefetch_related("translations")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @staticmethod
    @admin.display(description="Lessons")
    def format_lessons_for_admin(course: Course) -> str:
        return format_html_join(
            mark_safe("<br/>"),
            "{}",
            ((l,) for l in course.get_lessons_as_strings()),
        )

    @staticmethod
    @admin.display(description="E", boolean=True)
    def is_evaluated(course: Course) -> bool:
        return bool(course.survey_instances.all())

    @staticmethod
    @admin.display(description="C", boolean=True)
    def is_cancelled(course: Course) -> bool:
        return course.cancelled

    @staticmethod
    @admin.display(description="OS", boolean=True)
    def opens_soon(course: Course) -> bool:
        return course.opens_soon

    @staticmethod
    @admin.display(description="PR", boolean=True)
    def is_partner_required_at_signup(course: Course) -> bool:
        return course.partner_required_at_signup

    @staticmethod
    @admin.display(description="T", boolean=True)
    def are_teachers_welcomed(course: Course) -> bool:
        # annotated in get_queryset, Teach.welcomed would query once per teacher
        teaches = course.teaching.all()
        return bool(teaches) and all(t.has_sent_welcome for t in teaches)

    @staticmethod
    @admin.display(description="Price")
    def price(course: Course) -> str:
        if course.price_special:
            return course.price_special
        return f"{course.price_with_legi} / {course.price_without_legi}"

    @staticmethod
    @admin.display(description="Hours")
    def total_hours(course: Course) -> Decimal:
        return course.get_total_hours()

    @staticmethod
    @admin.display(description="#")
    def num_lessons(course: Course) -> int:
        return len(course.lesson_occurrences.all())

    @admin.display(boolean=True, description="Has description")
    def has_description_in_all_languages(self, obj: Course) -> bool:
        return TranslationUtils.is_field_translated_in_all_languages(
            obj, "description", HTMLUtils.html_has_text
        ) or TranslationUtils.is_field_translated_in_all_languages(
            obj.type, "description", HTMLUtils.html_has_text
        )


class CourseTypeRecommendationInline(admin.TabularInline):
    model = CourseTypeRecommendation
    fk_name = "course_type"
    extra = 0
    autocomplete_fields = ["participant_of"]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "participant_of":
            remove_related_buttons(formfield)
        return formfield


@admin.register(CourseType)
class CourseTypeAdmin(TranslatableAdmin):
    inlines = [CourseTypeRecommendationInline]
    list_display = (
        "title",
        "format_styles",
        "level",
        "couple_course",
        "has_description_in_all_languages",
    )
    list_filter = (
        "level",
        CourseTypeStyleFilter,
        "couple_course",
    )
    search_fields = ["translations__title", "translations__subtitle"]
    filter_horizontal = ["predecessors", "styles"]

    fieldsets = [
        (
            "Information",
            {
                "fields": [
                    "title",
                    "subtitle",
                    "description",
                    "information_for_participants",
                ]
            },
        ),
        ("Details", {"fields": ["level", "styles"]}),
        ("Options", {"fields": ["couple_course", "predecessors"]}),
    ]

    model = CourseType
    show_full_result_count = False

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("translations", "styles")

    @admin.display(boolean=True, description="Has description")
    def has_description_in_all_languages(self, obj: CourseType) -> bool:
        return TranslationUtils.is_field_translated_in_all_languages(
            obj, "description", HTMLUtils.html_has_text
        )


class SkillDanceLevelInline(admin.TabularInline):
    model = SkillDanceLevel
    extra = 0

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        # deleting a style would remove its level from everyone
        if db_field.name == "style":
            remove_related_buttons(formfield)
        return formfield


@admin.register(Skill)
class SkillAdmin(ModelAdmin):
    model = Skill
    list_display = [
        "user__email",
        "user__first_name",
        "user__last_name",
        "num_known_dances",
    ]
    search_fields = ["user__first_name", "user__last_name", "user__email"]
    readonly_fields = ["user"]
    inlines = [SkillDanceLevelInline]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Skill]:
        return (
            super()
            .get_queryset(request)
            .select_related("user")
            .prefetch_related("dance_levels__style")
        )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Skill = ...) -> bool:
        return False

    @staticmethod
    @admin.display(description="Number of known dances")
    def num_known_dances(skill: Skill) -> int:
        return len(skill.dance_levels.all())


@admin.register(Attendance)
class AttendanceAdmin(ModelAdmin):
    model = Attendance
    list_display = [
        "id",
        "lesson_occurrence__start",
        "user_name",
        "state",
        "role",
        "lesson_occurrence__course",
    ]
    search_fields = [
        "user__first_name",
        "user__last_name",
        "user__email",
        "lesson_occurrence__course__name",
    ]
    list_filter = ["state", "role"]
    show_full_result_count = False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "lesson_occurrence__course__offering",
                "user",
            )
        )

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=...) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    @staticmethod
    @admin.display(description="User")
    def user_name(attendance: Attendance) -> str:
        return attendance.user.get_full_name()


class SubscribeChangeList(ChangeList):
    def get_results(self, *args, **kwargs):
        super().get_results(*args, **kwargs)

        self.info = {
            "total": self.result_count,
            "accepted": 0,
            "rejected": 0,
            "max_subscribers": None,
        }
        course_consistent = True
        course = None
        for s in self.result_list:
            if s.state in SubscribeState.ACCEPTED_STATES:
                self.info["accepted"] += 1
            if s.state == SubscribeState.REJECTED_STATES:
                self.info["rejected"] += 1
            if course_consistent:
                if course is None:
                    course = s.course
                if s.course != course:
                    course_consistent = False
        if course_consistent and course is not None:
            self.info["max_subscribers"] = course.max_subscribers


class ReadOnlyInline(admin.TabularInline):
    """A list of records that are managed elsewhere."""

    extra = 0
    can_delete = False
    ordering = ["date"]

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ConfirmationInline(ReadOnlyInline):
    model = Confirmation
    fields = readonly_fields = ["date", "mail"]


class RejectionInline(ReadOnlyInline):
    model = Rejection
    fields = readonly_fields = ["date", "reason", "mail_sent", "mail"]


class PaymentReminderInline(ReadOnlyInline):
    model = PaymentReminder
    fields = readonly_fields = ["date", "mail"]


class SubscriptionPaymentInline(ReadOnlyInline):
    model = SubscriptionPayment
    fields = readonly_fields = ["payment", "payment_date", "amount"]
    ordering = ["payment__date"]

    @admin.display(description="Date")
    def payment_date(self, subscription_payment):
        return subscription_payment.payment.date.date()

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("payment")


@admin.register(Subscribe)
class SubscribeAdmin(UserFullNameAdminMixin, VersionAdmin):
    list_display = (
        "id",
        "state",
        "get_offering",
        "course",
        "matching_state",
        "user",
        "partner",
        "lead_follow",
        "get_user_gender",
        "get_user_body_height",
        "get_user_email",
        "get_user_student_status",
        "comment",
        "experience",
        "get_calculated_experience",
        "price_to_pay",
        "open_amount",
        "get_payment_state",
        "date",
        "get_additional_info",
    )
    list_display_links = ("id",)
    list_filter = (
        SubscribeOfferingListFilter,
        "date",
        "state",
        SubscribeCourseListFilter,
    )
    search_fields = [
        "user__username",
        "user__email",
        "user__first_name",
        "user__last_name",
        "partner__username",
        "partner__email",
        "partner__first_name",
        "partner__last_name",
        "usi",
    ]
    readonly_fields = (
        "state",
        "usi",
    )
    show_full_result_count = False

    autocomplete_fields = ["user", "partner"]

    model = Subscribe
    inlines = [
        SubscriptionPaymentInline,
        ConfirmationInline,
        RejectionInline,
        PaymentReminderInline,
    ]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj is not None:
            # disabled rather than read-only, so that moving to a course the
            # user is already in is still caught by the form
            for name in ("user", "personal_data_sharing"):
                if name in form.base_fields:
                    form.base_fields[name].disabled = True
        return form

    # reject instead, deleting notifies nobody and drops the history
    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[Subscribe]:
        return (
            super()
            .get_queryset(request)
            .prefetch_related(
                "partner",
                "user__profile",
                "user__subscriptions",
                "user__subscriptions__course",
                "user__subscriptions__course__offering",
                "user__subscriptions__course__type",
                "user__subscriptions__course__type__translations",
                "user__subscriptions__course__type__styles",
                "rejections",
                "price_reductions",
                "subscription_payments",
                "course",
                "course__period",
                "course__offering",
                "course__offering__period",
                "course__type",
                "course__type__styles",
                "course__type__styles__parent_style",
            )
        )

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # The price may have been lowered so far that nothing is left to pay
        obj.mark_as_paid_if_covered(request.user)

    actions = [
        match_partners,
        unmatch_partners,
        breakup_couple,
        confirm_subscriptions,
        unconfirm_subscriptions,
        confirm_subscriptions_allow_singles,
        reject_subscriptions,
        unreject_subscriptions,
        correct_matching_state_to_couple,
        emaillist,
        send_vouchers_for_subscriptions,
        admit_from_waiting_list,
        move_to_waiting_list,
        switch_out_partner,
    ]

    raw_id_fields = ("user", "partner", "course")

    change_list_template = "courses/admin/subscribe_change_list.html"

    def get_changelist(self, request):
        return SubscribeChangeList

    @staticmethod
    @admin.action(description="Calculated experience")
    def get_calculated_experience(subscription: Subscribe) -> str:
        from courses.services import calculate_relevant_experience

        def format_experience_item(item: tuple[CourseType, int]) -> str:
            type, count = item
            return str(type) + (f" ({count}x)" if count > 1 else "")

        relevant_courses = list(calculate_relevant_experience(subscription))
        limit = 3
        result = ", ".join(map(format_experience_item, relevant_courses[:limit]))

        if len(relevant_courses) > limit:
            result += f", plus {len(relevant_courses) - limit} more"

        return result

    @staticmethod
    @admin.action(description="Paid?")
    def get_payment_state(subscription: Subscribe) -> str:
        """searches for courses that the user did before in the system"""
        c = len(
            [
                other_subscription
                for other_subscription in subscription.user.subscriptions.all()
                if other_subscription.course != subscription.course
                and other_subscription.state in SubscribeState.TO_PAY_STATES
            ]
        )
        r = "Yes" if subscription.paid() else "No"

        if c > 0:
            # this user didn't pay for other courses
            r += f", owes {c} more"
        return r

    @staticmethod
    @admin.action(description="Additional Info")
    def get_additional_info(subscription: Subscribe) -> str | None:
        rejections = subscription.rejections.all()
        if rejections:
            reason = ", ".join([r.reason for r in rejections])
            return f"Rejected: {reason}"

        return None


@admin.register(Period)
class PeriodAdmin(admin.ModelAdmin):
    list_display = ("name", "date_from", "date_to")
    inlines = (PeriodCancellationInline,)

    def get_readonly_fields(self, request, obj=None):
        return ("date_from", "date_to") if is_past_period(obj) else ()


@admin.register(Teach)
class TeachAdmin(admin.ModelAdmin):
    raw_id_fields = ("teacher",)
    list_display = ("id", "teacher", "course", "welcomed")
    list_filter = (
        SubscribeOfferingListFilter,
        SubscribeCourseListFilter,
    )
    list_display_links = ("id",)
    search_fields = [
        "teacher__email",
        "teacher__first_name",
        "teacher__last_name",
        "course__name",
        "course__type__translations__title",
    ]
    show_full_result_count = False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("teacher", "course__offering")
            .annotate(
                is_welcomed=Exists(
                    TeacherWelcome.objects.filter(
                        teach=OuterRef("pk"), mail__status=STATUS.sent
                    )
                )
            )
        )

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "course":
            remove_related_buttons(formfield)
        return formfield

    @admin.display(description="Welcomed", boolean=True)
    def welcomed(self, obj: Teach) -> bool:
        return obj.is_welcomed


@admin.register(Style)
class StyleAdmin(TranslatableAdmin):
    list_display = ("name", "parent_style", "filter_enabled")
    list_filter = ("filter_enabled", StyleParentFilter, StyleChildrenOfFilter)

    def has_delete_permission(self, request, obj=None):
        # deleting takes it off course types and erases everyone's level for it
        # parler passes the translation when a single language is deleted
        in_use = (
            obj is not None
            and not hasattr(obj, "master")
            and (
                obj.course_types.exists()
                or obj.user_skills.exists()
                or obj.children.exists()
            )
        )
        return not in_use and super().has_delete_permission(request, obj)

    # deleting in bulk does not check each style
    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "parent_style":
            formfield.widget.can_delete_related = False
        return formfield


@admin.register(Room)
class RoomAdmin(TranslatableAdmin):
    fieldsets = [
        (
            "Information",
            {
                "fields": [
                    "name",
                    "address_street",
                    "address_plz",
                    "address_city",
                    "address_country",
                    "url",
                    "contact_info",
                    "description",
                    "instructions",
                    "disclaimer",
                    "information_for_participants",
                ]
            },
        )
    ]
    form = RoomAdminForm
    search_fields = ["name"]
    inlines = (RoomCancellationInline, RoomAccessCodeInline)


@admin.register(RoomCancellation)
class RoomCancellationAdmin(admin.ModelAdmin):
    form = RoomCancellationForm
    list_display = ["__str__", "date", "room"]
    search_fields = ["name", "room__name"]
    list_filter = ["date", RoomCancellationFilter]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("room")

    def has_change_permission(self, request, obj=None):
        return not is_past_cancellation(obj) and super().has_change_permission(
            request, obj
        )

    def has_delete_permission(self, request, obj=None):
        return not is_past_cancellation(obj) and super().has_delete_permission(
            request, obj
        )

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "room":
            remove_related_buttons(formfield)
        return formfield

    # deleting in bulk does not check each entry, so it would skip the lock
    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(Address)
class AddressAdmin(admin.ModelAdmin):
    def get_model_perms(self, request) -> dict:
        return {}


@admin.register(Voucher)
class VoucherAdmin(VersionAdmin):
    form = VoucherAdminForm
    list_display = (
        "key",
        "purpose",
        "comment_shortened",
        "amount",
        "redeemed_amount",
        "issued",
        "issuer",
        "sent_to_full_name",
        "redeemer",
        "used_timestamp",
        "offering",
        "course",
        "pdf_file",
        "expires",
    )
    list_filter = (
        "used",
        VoucherSentFilter,
        "purpose",
        VoucherIssuedDateFilter,
        VoucherOfferingListFilter,
        VoucherCourseListFilter,
        VoucherYearUsedListFilter,
    )
    search_fields = [
        "key",
        "comment",
        "subscription__user__first_name",
        "subscription__user__last_name",
        "subscription__user__username",
        "subscription__user__email",
        "sent_to__first_name",
        "sent_to__last_name",
        "sent_to__username",
        "sent_to__email",
    ]
    actions = [
        mark_voucher_as_used,
        export_vouchers_csv,
        export_vouchers_xlsx,
        email_vouchers,
        download_vouchers,
    ]
    readonly_fields = ("key", "used", "pdf_file", "subscription")
    raw_id_fields = ["sent_to"]
    show_full_result_count = False

    def has_change_permission(self, request, obj=None):
        # a used voucher is the record of what has been paid with it
        if obj and obj.used:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.used:
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        # would skip the check for used vouchers
        actions.pop("delete_selected", None)
        return actions

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "purpose":
            remove_related_buttons(formfield)
        return formfield

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "purpose",
                "sent_to",
                "subscription",
                "subscription__user",
                "subscription__course",
                "subscription__course__type",
                "subscription__course__offering",
            )
            .prefetch_related(
                "price_reductions", "subscription__course__type__translations"
            )
        )

    def sent_to_full_name(self, voucher: Voucher) -> str | None:
        if voucher.sent_to:
            return voucher.sent_to.get_full_name()

    sent_to_full_name.short_description = "sent to"

    def comment_shortened(self, voucher: Voucher, max_len: int = 30) -> str | None:
        if voucher.comment and len(voucher.comment) > max_len:
            return voucher.comment[:max_len] + "[...]"
        else:
            return voucher.comment

    comment_shortened.short_description = "comment"

    @staticmethod
    def amount(voucher: Voucher) -> str | None:
        if voucher.amount:
            return voucher.amount

    @staticmethod
    def redeemed_amount(voucher: Voucher) -> str | None:
        tot_amount = sum(
            [reduction.amount for reduction in voucher.price_reductions.all()]
        )
        if tot_amount != 0:
            return tot_amount

    @staticmethod
    def issuer(voucher: Voucher) -> str | None:
        first_version = (
            Version.objects.get_for_object(voucher)
            .order_by("revision__date_created")
            .first()
        )

        if not first_version:
            return None

        issuer = first_version.revision.user

        if issuer:
            return issuer.get_full_name()

    @staticmethod
    def used_timestamp(voucher: Voucher) -> str | None:
        reductions = voucher.price_reductions.all()
        if reductions:
            return reductions[0].created_at

    @staticmethod
    def offering(voucher: Voucher) -> str | None:
        if voucher.subscription:
            return voucher.subscription.course.offering.name

    @staticmethod
    def course(voucher: Voucher) -> str | None:
        if voucher.subscription:
            return voucher.subscription.course.type.title

    @staticmethod
    def redeemer(voucher: Voucher) -> str | None:
        if voucher.subscription:
            return voucher.subscription.user.get_full_name()


@admin.register(VoucherPurpose)
class VoucherPurposeAdmin(admin.ModelAdmin):
    list_display = ("name", "description")


@admin.register(StudentValidityGrant)
class StudentValidityGrantAdmin(admin.ModelAdmin):
    list_display = ["user", "valid_until", "issued_by", "issued_at"]
    search_fields = ["user__first_name", "user__last_name", "user__email"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

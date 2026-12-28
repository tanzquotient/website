import datetime as dt
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django import template
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache.utils import make_template_fragment_key
from django.db.models import Count, Q, QuerySet
from django.http import HttpRequest
from django.template.defaultfilters import date
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _

from courses import utils
from courses.cms_plugins import MyNextLessonsPlugin
from courses.models import (
    Attendance,
    Course,
    LeadFollow,
    LessonOccurrence,
    OfferingType,
    RejectionReason,
    Room,
    RoomAccessCode,
    Subscribe,
    SubscribeState,
    Voucher,
    Weekday,
)
from courses.services import get_offerings_by_year
from courses.services.cache import cached
from survey.models import Answer, SurveyInstance
from survey.models.types import QuestionType

register = template.Library()

TIME_ZONE = ZoneInfo(settings.TIME_ZONE)


@register.filter
def trans_weekday(key: str) -> str:
    return Weekday.WEEKDAYS_TRANSLATIONS[key]


@register.inclusion_tag(
    filename="courses/snippets/lesson_components/course_lessons.html"
)
def course_lessons_compact(course: Course) -> dict:
    lessons = list(course.lesson_occurrences.all())
    same_weekday = len({lesson.start.weekday() for lesson in lessons}) == 1
    same_start_time = len({l.start.astimezone(TIME_ZONE).time() for l in lessons}) == 1
    same_end_time = len({l.end.astimezone(TIME_ZONE).time() for l in lessons}) == 1
    is_regular = same_weekday and same_start_time and same_end_time
    if len(lessons) < 3 or not is_regular:
        return {"lines": [format_duration(l.start, l.end) for l in lessons]}

    last_lesson = lessons[-1]
    first_lesson = lessons[0]
    num_weeks = (last_lesson.start - first_lesson.start).days // 7
    lesson_dates = [lesson.start.date() for lesson in lessons]
    dates_in_period = [
        first_lesson.start.date() + timedelta(days=7 * i) for i in range(num_weeks + 1)
    ]
    cancellations = [d for d in dates_in_period if d not in lesson_dates]

    cancellation_lines = (
        [f"{_('Cancellations')}: {', '.join([format_date(c) for c in cancellations])}"]
        if cancellations
        else []
    )

    regular_lines = [
        (
            f"{date(first_lesson.start.astimezone(TIME_ZONE), 'D, H:i')} - "
            f"{date(first_lesson.end.astimezone(TIME_ZONE), 'H:i')}, "
            f"{format_period(start=first_lesson.start.date(), end=last_lesson.end.date())}"
        ),
    ]

    if len(lessons) <= len(regular_lines) + len(cancellation_lines):
        return {"lines": [format_duration(l.start, l.end) for l in lessons]}

    return {"lines": regular_lines + cancellation_lines}


@register.inclusion_tag(
    filename="courses/snippets/lesson_components/course_lessons.html"
)
def course_lessons_detailed(course: Course) -> dict:
    if len(course.rooms) < 2:
        return course_lessons_compact(course)

    lines = []
    lesson_occurrences: QuerySet[LessonOccurrence] = course.lesson_occurrences.all()
    for lesson in lesson_occurrences:
        lesson: LessonOccurrence
        lines += [
            (
                f"{date(lesson.start.astimezone(TIME_ZONE), 'D, d. b, H:i')} - "
                f"{date(lesson.end.astimezone(TIME_ZONE), 'H:i')}, "
                f"{lesson.room.name}"
            )
        ]

    return {"lines": lines}


@register.inclusion_tag(filename="courses/plugins/next_lessons/index.html")
def my_next_lessons_plugin(request: HttpRequest) -> dict:
    context = MyNextLessonsPlugin.create_context(request.user)
    context["request"] = request
    return context


@register.simple_tag
def format_duration(start: datetime, end: datetime) -> str:
    start = start.astimezone(TIME_ZONE)
    end = end.astimezone(TIME_ZONE)
    date_now = datetime.now()
    current_year = date_now.year
    format_date_without_year = start.year == end.year and start.year == current_year
    date_part = "d. N" if format_date_without_year else "d. N Y"
    date_format = f"D, {date_part}"
    time_format = "H:i"
    date_time_format = f"{date_format}, {time_format}"
    if start.date() == end.date():
        return f"{date(start, 'D')}, {date(start, time_format)} - {date(end, time_format)}, {date(start, date_part)}"

    return f"{date(start, date_time_format)} - {date(end, date_time_format)}"


@register.simple_tag
def format_period(start: dt.date, end: dt.date) -> str:
    today = dt.date.today()
    current_year = today.year
    format_date_without_year = start.year == end.year and start.year == current_year
    date_format = "d. N" if format_date_without_year else "d. N Y"
    return f"{date(start, date_format)} - {date(end, date_format)}"


@register.simple_tag
def format_date(value: dt.date) -> str:
    today = dt.date.today()
    current_year = today.year
    format_date_without_year = value.year == current_year
    date_format = "d. N" if format_date_without_year else "d. N Y"
    return date(value, date_format)


@register.inclusion_tag(filename="courses/snippets/offerings_list.html")
def offerings_list(detail_url: str, only_public: bool = True) -> dict:
    offering_types = [OfferingType.REGULAR, OfferingType.IRREGULAR]
    return {
        "detail_url": detail_url,
        "offerings": get_offerings_by_year(offering_types, only_public),
        "offering_types": offering_types,
    }


@register.inclusion_tag(filename="courses/snippets/course_reviews.html")
def course_reviews(course: Course, user: User, request: HttpRequest) -> dict:
    def compute() -> dict:
        course_answers = Answer.objects.filter(
            survey_instance__course__type=course.type,
        )

        course_teachers = course.get_teachers()
        teachers_answers = Answer.objects.exclude(
            survey_instance__course__type=course.type,
        ).filter(survey_instance__course__teaching__teacher__in=course_teachers)
        return {
            "course_reviews": course_reviews_for_queryset(
                course_answers, course_teachers
            ),
            "teachers_reviews": course_reviews_for_queryset(
                teachers_answers, course_teachers
            ),
        }

    cache_key = make_template_fragment_key(
        "course_reviews_data", [course.id, get_language()]
    )
    reviews_data = cached(cache_key, compute, 60 * 60 * 24)
    return dict(course=course, user=user, request=request, **reviews_data)


def course_reviews_for_queryset(
    answers: QuerySet[Answer], teachers: list[User]
) -> list:
    text_answers = (
        answers.filter(
            question__type=QuestionType.FREE_FORM,
            hide_from_public_reviews=False,
            question__public_review=True,
        )
        .annotate(
            matching_teachers=Count(
                "survey_instance__course__teaching",
                filter=Q(survey_instance__course__teaching__teacher__in=teachers),
            ),
        )
        .prefetch_related(
            "survey_instance",
            "question",
            "survey_instance__course__room",
            "survey_instance__course__type",
            "survey_instance__course__teaching__teacher",
        )
        .order_by("-matching_teachers", "-survey_instance__last_update")
        .distinct()
    )

    return [
        {
            "text": answer.value,
            "date": answer.survey_instance.last_update,
            "course": answer.survey_instance.course,
        }
        for answer in text_answers
    ]


@register.simple_tag
def user_has_taken_course(
    course: Course, user: User, include_same_type: bool = True
) -> bool:
    course_query = (
        Q(course__type=course.type) if include_same_type else Q(course=course)
    )

    subscriptions = Subscribe.objects.filter(
        course_query,
        user=user,
        state__in=SubscribeState.ACCEPTED_STATES,
    ).all()

    return any(subscription.course.is_over() for subscription in subscriptions)


@register.simple_tag
def user_can_review(course: Course, user: User, include_same_type: bool = True) -> bool:
    course_query = (
        Q(course__type=course.type) if include_same_type else Q(course=course)
    )
    expire_date_query = Q(url_expire_date__gte=timezone.now()) | Q(url_expire_date=None)

    return SurveyInstance.objects.filter(
        expire_date_query, course_query, user=user
    ).exists()


@register.simple_tag
def user_has_reviewed(
    course: Course, user: User, include_same_type: bool = True
) -> bool:
    course_query = (
        Q(course__type=course.type) if include_same_type else Q(course=course)
    )

    return not SurveyInstance.objects.filter(
        course_query, user=user, is_completed=False
    ).exists()


@register.simple_tag
def get_link_to_course_evaluation(
    course: Course, user: User, include_same_type: bool = True
) -> str:
    expire_date_query = Q(url_expire_date__gte=timezone.now()) | Q(url_expire_date=None)

    survey_instance = SurveyInstance.objects.filter(
        expire_date_query, user=user, is_completed=False, course=course
    )

    if include_same_type and survey_instance.count() == 0:
        survey_instance = SurveyInstance.objects.filter(
            expire_date_query, user=user, is_completed=False, course__type=course.type
        )

    return survey_instance[0].create_full_url() if survey_instance.count() > 0 else "#"


@register.simple_tag
def has_open_surveys(user: User) -> bool:
    expire_date_query = Q(url_expire_date__gte=timezone.now()) | Q(url_expire_date=None)

    return SurveyInstance.objects.filter(
        expire_date_query, user=user, is_completed=False, course__isnull=False
    ).exists()


@register.simple_tag
def get_open_surveys(user: User) -> tuple[SurveyInstance]:
    expire_date_query = Q(url_expire_date__gte=timezone.now()) | Q(url_expire_date=None)

    return tuple(
        SurveyInstance.objects.filter(
            expire_date_query, user=user, is_completed=False, course__isnull=False
        ).all()
    )


@register.simple_tag
def get_vouchers_for_user(user: User):
    if not user or getattr(user, "is_anonymous", False):
        return Voucher.objects.none()

    today = dt.date.today()
    return (
        Voucher.objects.filter(sent_to=user, used=False)
        .filter(Q(expires__isnull=True) | Q(expires__gte=today))
        .order_by("expires")
    )


@register.simple_tag
def role(user: User, lesson: LessonOccurrence) -> str:
    return utils.role(user.id, lesson)


@register.simple_tag
def has_assigned_role(user: User, course: Course) -> bool:
    return role(user, course) != LeadFollow.NO_PREFERENCE


@register.simple_tag
def attendance_state(user: User, lesson: LessonOccurrence) -> str:
    for attendance in lesson.attendances.all():
        if attendance.user_id == user.id:
            return attendance.state
    return Attendance.DEFAULT_STATE


@register.filter(name="is_over_since")
def is_over_since(course: Course, days: int) -> bool:
    return course.is_over_since(days=days)


@register.filter(name="missing_presence_data")
def missing_presence_data(course: Course) -> bool:
    now = timezone.localtime(timezone.now())
    return any(
        occurrence.end <= now and not occurrence.teachers.all()
        for occurrence in course.lesson_occurrences.all()
    )


@register.filter(name="get_waiting_list_length")
def get_waiting_list_length(course: Course, lead_follow: str = "no_preference") -> int:
    if lead_follow == "lead":
        lead_follow = LeadFollow.LEAD
    elif lead_follow == "follow":
        lead_follow = LeadFollow.FOLLOW
    else:
        lead_follow = LeadFollow.NO_PREFERENCE
    return course.get_waiting_list_length(lead_follow=lead_follow)


@register.filter(name="get_position_on_waiting_list")
def get_position_on_waiting_list(course: Course, user: User) -> int:
    # get user's subscription for course
    subscription = next(s for s in course.subscriptions.all() if s.user_id == user.id)
    return subscription.get_position_on_waiting_list()


@register.filter(name="user_can_subscribe")
def user_can_subscribe(course: Course, user: User) -> bool:
    return course.user_can_subscribe(user=user)


@register.filter(name="is_couple")
def is_couple(subscribe: Subscribe) -> bool:
    return subscribe.is_couple()


@register.filter(name="get_user_subscription")
def get_user_subscription(course: Course, user: User) -> Subscribe:
    return next(s for s in course.subscriptions.all() if s.user_id == user.id)


@register.filter(name="get_waiting_list_composition")
def get_waiting_list_composition(course: Course) -> list | None:
    waiting_list_subscriptions: list[Subscribe] = [
        s for s in course.subscriptions.all() if s.is_waiting_list()
    ]
    if not waiting_list_subscriptions:
        return None

    composition = []

    # couples
    n_couples = len([s for s in waiting_list_subscriptions if s.is_couple()]) // 2
    composition.append(
        _("One couple")
        if n_couples == 1
        else f"{n_couples} {_('couples')}"
        if n_couples > 0
        else None
    )

    # individuals
    for lead_follow, text in [
        (
            LeadFollow.LEAD,
            lambda n: (
                _("One individual leader")
                if n == 1
                else f"{n} {_('individual leaders')}"
                if n > 0
                else None
            ),
        ),
        (
            LeadFollow.FOLLOW,
            lambda n: (
                _("One individual follower")
                if n == 1
                else f"{n} {_('individual followers')}"
                if n > 0
                else None
            ),
        ),
        (
            LeadFollow.NO_PREFERENCE,
            lambda n: (
                _("One person with no lead or follow preference")
                if n == 1
                else (
                    f"{n} {_('people with no lead or follow preference')}"
                    if n > 0
                    else None
                )
            ),
        ),
    ]:
        composition.append(
            text(
                len(
                    [
                        s
                        for s in waiting_list_subscriptions
                        if s.lead_follow == lead_follow and not s.is_couple()
                    ]
                )
            )
        )

    return [text for text in composition if text is not None]


@register.filter(name="is_user_eligible_for_early_signup")
def is_user_eligible_for_early_signup(course: Course, user: User):
    return course.is_user_eligible_for_early_signup(user)


@register.filter(name="rejection_reason")
def rejection_reason(subscription: Subscribe) -> str:
    rejections = sorted(subscription.rejections.all(), key=lambda r: r.pk)
    return rejections[-1].reason if rejections else RejectionReason.UNKNOWN


@register.filter(name="rejection_reason_text")
def rejection_reason_text(reason: RejectionReason) -> str:
    if reason == RejectionReason.USER_CANCELLED:
        return _("You cancelled")
    if reason == RejectionReason.COURSE_CANCELLED:
        return _("Course cancelled")
    return _("Rejected")


@register.filter(name="rejection_reason_info")
def rejection_reason_info(reason: RejectionReason) -> str:
    if reason == RejectionReason.USER_CANCELLED:
        return _("You deregistered from this course")
    if reason == RejectionReason.COURSE_CANCELLED:
        return _("This course could unfortunately not take place.")
    return _("Rejected subscription info")


@register.inclusion_tag(
    filename="courses/snippets/lead_follow_selector.html", takes_context=True
)
def lead_follow_selector(
    context: dict, show_waiting_list: bool, course: Course
) -> dict:
    context.update(
        {
            "leaders_waiting_list": show_waiting_list
            and not course.has_free_places_for_leaders,
            "no_preference_waiting_list": show_waiting_list
            and not course.has_free_places_for_leaders
            and not course.has_free_places_for_followers,
            "followers_waiting_list": show_waiting_list
            and not course.has_free_places_for_followers,
        }
    )
    return context


@register.simple_tag
def get_room_access_codes(
    room: Room, user: User, course_or_event, code_date: dt.date | None = None
) -> QuerySet:
    qs = room.get_access_codes(code_date)
    viewable_pks = [
        ac.pk for ac in qs if can_view_room_access_code(ac, user, course_or_event)
    ]
    return qs.filter(pk__in=viewable_pks)


@register.simple_tag
def requires_reveal_logging(access_code: RoomAccessCode | None) -> bool:
    """Return True if viewing this code must be logged (RESPONSIBLE or STAFF visibility)."""
    if not access_code:
        return False
    return access_code.visibility in {
        RoomAccessCode.Visibility.RESPONSIBLE,
        RoomAccessCode.Visibility.STAFF,
    }


@register.simple_tag
def can_view_room_access_code(
    access_code: RoomAccessCode | None, user: User, course_or_event
) -> bool:
    """Return True if `user` is allowed to view `access_code`. Works for courses and events."""
    if not access_code:
        return False
    visibility = access_code.visibility

    if user.is_staff or visibility == RoomAccessCode.Visibility.PUBLIC:
        return True

    if visibility == RoomAccessCode.Visibility.RESPONSIBLE:
        return user in course_or_event.get_responsible()

    if visibility == RoomAccessCode.Visibility.PARTICIPANTS:
        return (
            user in course_or_event.get_participants()
            or user in course_or_event.get_responsible()
        )

    return False


@register.simple_tag
def show_restricted_room_access_code_alert(
    access_code: RoomAccessCode | None, user: User, course_or_event
) -> bool:
    if not access_code:
        return False
    visibility = access_code.visibility

    if visibility == RoomAccessCode.Visibility.RESPONSIBLE:
        return user.is_staff or user in course_or_event.get_responsible()

    if visibility == RoomAccessCode.Visibility.STAFF:
        return user.is_staff

    return False


@register.simple_tag
def can_manage_course(user: User, course: Course) -> bool:
    """Same rule as the TeacherOfCourseOnly views"""
    return (
        user.has_perm("courses.change_subscribe")
        or user.teaching_courses.filter(course=course).exists()
    )

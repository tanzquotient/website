import hashlib
import json
import logging
import os
from datetime import UTC, timedelta
from functools import wraps

from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.auth.views import redirect_to_login
from django.contrib.sites.shortcuts import get_current_site
from django.contrib.syndication.views import add_domain
from django.core.cache import cache
from django.core.cache.utils import make_template_fragment_key
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.db.models.functions import TruncDate
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.utils.html import strip_tags
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_cookie
from django.views.generic.edit import FormView
from icalendar import Calendar, Event, vDatetime, vDuration, vText

from courses.forms import UserEditForm, create_initial_from_user
from courses.models.choices import SubscribeState
from courses.utils import find_duplicate_users, merge_duplicate_users
from events.models import Event as EventModel
from payment.permissions import can_view_finance_data
from tq_website import settings
from utils import export
from utils.plots import plot_figure
from utils.tables.table_view_or_export import table_view_or_export

from . import figures, services
from .forms.subscribe_form import SubscribeForm
from .models import (
    Course,
    LessonOccurrence,
    Offering,
    OfferingType,
    RejectionReason,
    RoomAccessCode,
    RoomAccessCodeView,
    Style,
    Subscribe,
)
from .services.data.teachers_overview import (
    get_teacher_lessons_data,
    get_teachers_overview_data,
)
from .services.recommendations import recommended_section
from .utils import course_filter

log = logging.getLogger("tq")


# Create your views here.


def course_list(
    request, subscription_type="all", style_name="all", show_preview=False
) -> HttpResponse:
    template_name = "courses/list.html"

    context = course_list_context(
        subscription_type=subscription_type,
        style_name=style_name,
        show_preview=show_preview,
    )
    context = add_recommendations(context, request.user)
    return render(request, template_name, context)


def add_recommendations(context: dict, user: User | AnonymousUser) -> dict:
    """Kept apart from course_list_context, which is cached for all users"""
    sections = [s for o in context["offerings"] for s in o["sections"]]
    return {**context, "recommended": recommended_section(user, sections)}


def course_list_context(
    subscription_type="all", style_name="all", show_preview=False
) -> dict:
    cache_key = make_template_fragment_key(
        "course_list_context",
        [subscription_type, style_name, show_preview, get_language()],
    )
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    filter_styles = Style.objects.filter(filter_enabled=True)
    style_lookup = {s.pk: s for s in Style.objects.all()}

    def matches_filter(c: Course) -> bool:
        return course_filter(
            c, show_preview, subscription_type, style_name, filter_styles, style_lookup
        )

    offerings = services.get_offerings_to_display(show_preview).prefetch_related(
        "translations",
    )
    c_offerings = []
    for offering in offerings:
        offering_sections = services.get_sections(offering, matches_filter)

        if offering_sections:
            c_offerings.append(
                {
                    "offering": offering,
                    "sections": offering_sections,
                }
            )
    context = {
        "offerings": c_offerings,
        "filter": {
            "styles": {
                "available": filter_styles,
                "selected": style_name,
            },
            "subscription_type": subscription_type,
        },
    }
    cache.set(cache_key, context, 60 * 60)
    return context


@cache_page(60 * 60)
def archive(request: HttpRequest) -> HttpResponse:
    template_name = "courses/archive.html"
    context = {}
    return render(request, template_name, context)


@staff_member_required
def course_list_preview(request) -> HttpResponse:
    return course_list(request, show_preview=True)


@cache_page(5 * 60)
@vary_on_cookie
def offering_by_id(request: HttpRequest, offering_id: int) -> HttpResponse:
    template_name = "courses/offering.html"
    offering = get_object_or_404(Offering.objects, id=offering_id)
    if not offering.is_public():
        raise Http404()
    sections = services.get_sections(offering)
    context = {
        "offering": offering,
        "sections": sections,
        "recommended": recommended_section(request.user, sections),
        "limit_per_section": sum(len(section["courses"]) for section in sections),
    }
    return render(request, template_name, context)


def course_detail(request: HttpRequest, course_id: int) -> HttpResponse:
    try:
        course = (
            Course.objects.select_related("type", "offering", "room")
            .prefetch_related(
                "translations",
                "type__translations",
                "type__styles__translations",
                "room__translations",
                "room__cancellations",
                "lesson_occurrences__room",
                "subscriptions",
                "subscriptions__user",
                "regular_lessons__exceptions",
                "irregular_lessons",
                "teaching__teacher__functions",
                "teaching__teacher__profile",
                "teaching__teacher__teaching_courses__course__lesson_occurrences",
                "teaching__teacher__teaching_courses__course__irregular_lessons",
                "teaching__teacher__teaching_courses__course__regular_lessons",
                "teaching__teacher__teaching_courses__course__period",
                "teaching__teacher__teaching_courses__course__offering__period",
            )
            .get(id=course_id)
        )
    except Course.DoesNotExist:
        raise Http404()

    context = {
        "menu": "courses",
        "course": course,
        "user": request.user,
    }
    return render(request, "courses/course_detail.html", context)


@staff_member_required
def room_calendar(request: HttpRequest) -> HttpResponse:
    context = {}
    user = request.user
    if not (
        user.has_perm("courses.view_room")
        and user.has_perm("courses.view_course")
        and user.has_perm("events.view_event")
    ):
        raise PermissionDenied

    return render(request, "courses/room_calendar/calendar.html", context)


def _lesson_to_ical_event(
    course: Course,
    lesson_occurrence: LessonOccurrence,
    request: HttpRequest,
    subscription: Subscribe = None,
):
    event = Event()
    event["dtstart"] = vDatetime(lesson_occurrence.start.astimezone(UTC))
    event["dtend"] = vDatetime(lesson_occurrence.end.astimezone(UTC))

    course_title = course.type.title
    event_title = course_title
    tentative = False
    if subscription:
        if subscription.state == SubscribeState.WAITING_LIST:
            event_title = f"[{_('Waiting list')}] {course_title}"
            tentative = True
        elif subscription.state not in SubscribeState.ACCEPTED_STATES:
            event_title = f"[{_('Tentative')}] {course_title}"
            tentative = True

    event.add("summary", vText(event_title))
    if tentative:
        event.add("status", vText("TENTATIVE"))
    event.add("location", vText(lesson_occurrence.room or course.room))
    event.add(
        "description",
        "\n\n".join(
            [
                strip_tags(string)
                for string in [
                    course.safe_translation_getter("description"),
                    course.type.safe_translation_getter("description"),
                    course.format_prices(),
                    (
                        f"{_('Teachers')}: {course.format_teachers}"
                        if course.get_teachers()
                        else None
                    ),
                ]
                if string
            ]
        ),
    )
    event.add(
        "url",
        add_domain(
            get_current_site(request),
            reverse("courses:course_detail", kwargs={"course_id": course.id}),
            request.is_secure(),
        ),
    )

    # Attendees:
    # Could possibly add teachers, students, etc.
    # However, exposing the E-Mail is not ok, and attendees don't exist without,
    # so we don't add any attendees. If we did, the code would look like this:
    # for teacher in course.get_teachers():
    #     if teacher.email is not None:
    #         attendee = vCalAddress("MAILTO:{}".format(teacher.email))
    #         attendee.params['cn'] = vText(teacher.first_name + " "  + teacher.last_name)
    #         attendee.params['ROLE'] = vText('Teacher')
    #         event.add('attendee', attendee, encode=0)

    return event


def _event_to_ical_event(event: EventModel, request: HttpRequest) -> Event:
    calendar_event = Event()
    calendar_event["dtstart"] = vDatetime(event.start.astimezone(UTC))
    calendar_event["dtend"] = vDatetime(event.end.astimezone(UTC))

    calendar_event.add("summary", vText(event.name))
    if event.room:
        calendar_event.add("location", vText(event.room.name))
    calendar_event.add(
        "url",
        add_domain(
            get_current_site(request),
            reverse("events:detail", kwargs={"event_id": event.id}),
            request.is_secure(),
        ),
    )
    return calendar_event


def course_ical(request: HttpRequest, course_id: int) -> HttpResponse:
    cache_key = make_template_fragment_key("course_ical", [course_id])
    response = cache.get(cache_key)
    if response:
        return response

    course: Course = get_object_or_404(
        Course.objects.select_related("type").prefetch_related(
            "translations",
            "type__translations",
            "teaching__teacher__profile",
            "lesson_occurrences__room",
        ),
        id=course_id,
    )
    cal = Calendar()
    cal.add("version", "2.0")
    cal.add("prodid", f"-//Tanzquotient calendar for course {course_id}//mxm.dk//")
    cal.add("name", course.type.title)
    for occurrence in course.lesson_occurrences.all():
        event = _lesson_to_ical_event(course, occurrence, request)
        cal.add_component(event)

    response = HttpResponse(cal.to_ical(), content_type="text/calendar")
    cache.set(cache_key, response, 60 * 60 * 24)
    return response


@login_required
def subscribe_form(request: HttpRequest, course_id: int) -> HttpResponse:
    course: Course = get_object_or_404(Course.objects, id=course_id)

    # If user already signed up or sign up not possible: redirect to course detail
    if not course.user_can_subscribe(request.user):
        return redirect("courses:course_detail", course_id=course_id)

    # If user has overdue payments -> block subscribing to new courses
    if request.user.profile.subscriptions_with_overdue_payment():
        return render(
            request,
            "courses/overdue_payments.html",
            {
                "email_address": settings.EMAIL_ADDRESS_FINANCES,
                "payment_account": settings.PAYMENT_ACCOUNT["default"],
            },
        )

    # Get form
    form_data = request.POST if request.method == "POST" else None
    form = SubscribeForm(user=request.user, course=course, data=form_data)

    # Sign up user for course if form is valid
    if form.is_valid():
        subscription = services.subscribe(course, request.user, form.cleaned_data)
        context = {
            "course": course,
            "subscription": subscription,
            "waiting_list": subscription.state == SubscribeState.WAITING_LIST,
        }
        return render(request, "courses/course_subscribe_status.html", context=context)

    # Render sign up form

    # Only include past partners who currently have profile-level sharing
    # enabled and whose partner-subscription (at the time) had
    # `personal_data_sharing` enabled as well.
    partners_set = set()
    qs = request.user.subscriptions.select_related("partner__profile").filter(
        partner__isnull=False, partner__profile__personal_data_sharing=True
    )
    for subscribe in qs.all():
        partner = subscribe.partner
        partner_sub = subscribe.get_partner_subscription()
        if partner_sub is None or not partner_sub.personal_data_sharing:
            continue
        partners_set.add((partner.get_full_name(), partner.email))

    past_partners = sorted(partners_set)

    context = {
        "course": course,
        "form": form,
        "past_partners": past_partners,
    }
    return render(request, "courses/course_subscribe_form.html", context)


@staff_member_required
def confirmation_check(request: HttpRequest) -> HttpResponse:
    template_name = "courses/confirmation_check.html"
    context = {}

    context.update(
        {
            "subscriptions": Subscribe.objects.accepted()
            .select_related()
            .filter(confirmations__isnull=True)
            .all()
        }
    )
    return render(request, template_name, context)


@staff_member_required
@permission_required("auth.delete_user", raise_exception=True)
def duplicate_users(request: HttpRequest) -> HttpResponse:
    template_name = "courses/duplicate_users.html"
    context = {}
    users = []
    user_aliases = {}

    # if this is a POST request we need to process the form data
    if (
        request.method == "POST"
        and "post" in request.POST
        and request.POST["post"] == "yes"
    ):
        duplicates_ids = request.session["duplicates"]
        to_merge = {}
        for primary_id, aliases_ids in duplicates_ids.items():
            to_merge_aliases = []
            for alias_id in aliases_ids:
                key = f"{primary_id}-{alias_id}"
                if key in request.POST and request.POST[key] == "yes":
                    to_merge_aliases.append(alias_id)
            if to_merge_aliases:
                to_merge[primary_id] = to_merge_aliases
        log.info(to_merge)
        merge_duplicate_users(to_merge)
    else:
        duplicates = find_duplicate_users()
        for primary, aliases in duplicates.items():
            users.append(User.objects.get(id=primary))
            user_aliases[primary] = list(User.objects.filter(id__in=aliases))

        # for use when form is submitted
        request.session["duplicates"] = duplicates

    context.update({"users": users, "user_aliases": user_aliases})
    return render(request, template_name, context)


def offering_time_chart_dict(offering: Offering) -> dict:
    traces = []
    for c in offering.course_set.reverse():
        rows = (
            c.subscriptions.annotate(d=TruncDate("date"))
            .values("d")
            .annotate(count=Count("id"))
            .order_by("d")
        )
        traces.append(
            {
                "name": c.name,
                "x": [str(r["d"]) for r in rows],
                "y": [r["count"] for r in rows],
            }
        )

    daily_counts = (
        Subscribe.objects.filter(course__offering_id=offering.id)
        .annotate(d=TruncDate("date"))
        .values("d")
        .annotate(count=Count("id"))
        .order_by("d")
    )
    trace_total = {"x": [], "y": []}
    cumulative = 0
    for row in daily_counts:
        cumulative += row["count"]
        trace_total["x"].append(str(row["d"]))
        trace_total["y"].append(cumulative)

    return {
        "traces": traces,
        "trace_total": trace_total,
    }


def can_view_teacher_salaries(user) -> bool:
    return can_view_finance_data(user) or user.has_perm("courses.view_teacher_salaries")


def teacher_salaries_access_required(view):
    """Finance data, or teacher salaries only (e.g. the "VSETH Finanzen" group)."""

    @wraps(view)
    def wrapper(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not can_view_teacher_salaries(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


@teacher_salaries_access_required
def teachers_overview(request: HttpRequest) -> HttpResponse:
    return table_view_or_export(
        request,
        _("Teachers overview"),
        "courses:teachers_overview",
        get_teachers_overview_data(
            use_html=request.GET.get("format") not in {"excel", "csv"}
        ),
    )


@teacher_salaries_access_required
def teacher_lessons(request: HttpRequest, teacher_id: int) -> HttpResponse:
    teacher = get_object_or_404(User, pk=teacher_id)
    title = _("Lessons taught by %(teacher)s") % {"teacher": teacher.get_full_name()}
    export_format = request.GET.get("format", None)
    data = get_teacher_lessons_data(
        teacher,
        use_html=export_format not in ["excel", "csv"],
        # same users the teacher presence page lets in (besides the course's teachers)
        link_courses=request.user.is_staff
        or request.user.has_perm("courses.change_lessonoccurrence"),
    )

    if export_format in ["excel", "csv"]:
        return export(export_format, title=title, data=data)

    return render(
        request,
        "courses/auth/teacher_lessons.html",
        {"teacher": teacher, "title": title, "data": data},
    )


@staff_member_required
def subscription_overview(request: HttpRequest) -> HttpResponse:
    figure_types = {
        "status": {
            "title": _("By subscription status"),
            "plot": figures.offering_state_status,
        },
        "affiliation": {
            "title": _("By affiliation"),
            "plot": figures.offering_by_student_status,
        },
        "matching": {
            "title": _("By matching states"),
            "plot": figures.offering_matching_status,
        },
        "lead_follow": {
            "title": _("By lead and follow"),
            "plot": figures.offering_lead_follow_couple,
        },
    }
    figure_type: str = request.GET.get("figure_type", "status")
    return render(
        request,
        "courses/auth/subscription_overview.html",
        {
            "figure_type": figure_type,
            "figure_types": [(k, v["title"]) for k, v in figure_types.items()],
            "plots": {
                offering_type: plot_figure(
                    figure_types[figure_type]["plot"](offering_type)
                )
                for offering_type in [OfferingType.REGULAR, OfferingType.IRREGULAR]
            },
        },
    )


@staff_member_required
def offering_overview(request: HttpRequest, offering_id: int) -> HttpResponse:
    template_name = "courses/auth/offering_overview.html"
    context = {}

    offering = Offering.objects.get(id=offering_id)

    context["offering"] = offering
    context["place_chart"] = plot_figure(
        figures.courses_confirmed_matched_lead_follow_free(offering)
    )
    context["time_chart"] = offering_time_chart_dict(offering)
    return render(request, template_name, context)


@login_required
def user_courses(request: HttpRequest) -> HttpResponse:
    template_name = "user/user_courses.html"
    user_id = request.user.id
    user: User = (
        User.objects.filter(id=user_id)
        .prefetch_related(
            "profile",
            "teaching_courses__course__lesson_occurrences__room",
            "teaching_courses__course__lesson_occurrences__teachers",
            "teaching_courses__course__survey_instances__survey",
            "teaching_courses__course__subscriptions",
            "teaching_courses__course__type__translations",
            "teaching_courses__course__period",
            "teaching_courses__course__offering__period",
            "lesson_occurrences__course__lesson_occurrences__room",
            "lesson_occurrences__course__lesson_occurrences__teachers",
            "lesson_occurrences__course__survey_instances__survey",
            "lesson_occurrences__course__subscriptions",
            "lesson_occurrences__course__type__translations",
            "lesson_occurrences__course__period",
            "lesson_occurrences__course__offering__period",
        )
        .get()
    )
    profile = user.profile
    subscriptions = list(
        user.subscriptions.select_related(
            "course", "course__type", "course__room", "course__offering", "partner"
        )
        .prefetch_related(
            "course__type__translations",
            "course__lesson_occurrences__room",
            "course__irregular_lessons__lesson_details__room__cancellations",
            "course__regular_lessons__exceptions__lesson_details__room__cancellations",
            "course__room__cancellations",
            "course__subscriptions",
            "price_reductions",
            "course__period__cancellations",
            "course__offering__period__cancellations",
            "rejections",
            "partner__profile",
        )
        .order_by("-date")
    )
    waiting_list_subscriptions = [s for s in subscriptions if s.is_waiting_list()]
    unpaid_subscriptions = [
        s for s in subscriptions if s.state in SubscribeState.TO_PAY_STATES
    ]
    overdue_subscriptions = [s for s in subscriptions if s.is_payment_overdue()]
    context = {
        "user": user,
        "profile": profile,
        "subscriptions": subscriptions,
        "waiting_list_subscriptions": waiting_list_subscriptions,
        "unpaid_subscriptions": unpaid_subscriptions,
        "overdue_subscriptions": overdue_subscriptions,
        "token": _user_specific_token(user),
        "payment_account": settings.PAYMENT_ACCOUNT["default"],
    }
    return render(request, template_name, context)


def _user_specific_token(user: User) -> str:
    # without needing to extend the user, we can use its joined date (& time!),
    # salt it with the secret key, and we should have an acceptable (-> hardly guessable) hash
    str_to_hash = "{}-{}-{}".format(
        user.date_joined, os.environ.get("SECRET_KEY"), user.username
    )
    return hashlib.sha256(str_to_hash.encode()).hexdigest()


def user_ical(request: HttpRequest, user_id: int) -> HttpResponse:
    user = get_object_or_404(User, pk=user_id)

    security_token = request.GET.get("token", "")
    if security_token != _user_specific_token(user):
        raise PermissionDenied()

    cache_key = make_template_fragment_key("user_ical", [user_id])
    response = cache.get(cache_key)
    if response:
        return response

    cal = Calendar()
    cal.add("version", "2.0")
    cal.add("prodid", f"-//Tanzquotient calendar for {user.get_full_name()}//mxm.dk//")
    cal.add("name", f"Tanzquotient - {user.get_full_name()} courses")
    cal.add("refresh-interval", vDuration(timedelta(hours=12)))
    prefetch = [
        "course__translations",
        "course__type__translations",
        "course__room",
        "course__lesson_occurrences__room",
        "course__teaching__teacher__profile",
    ]
    subscriptions = Subscribe.objects.filter(user=user).prefetch_related(*prefetch)
    courses_as_student = {
        subscription.course: subscription
        for subscription in subscriptions
        if subscription.state not in SubscribeState.REJECTED_STATES
    }
    teachings = user.teaching_courses.prefetch_related(*prefetch).all()
    courses_as_teacher = [t.course for t in teachings if not t.course.cancelled]
    courses = courses_as_student.keys() | set(courses_as_teacher)
    for course in courses:
        subscription = courses_as_student.get(course)
        for occurrence in course.lesson_occurrences.all():
            cal.add_component(
                _lesson_to_ical_event(course, occurrence, request, subscription)
            )
    events = user.resposible_for_events.all()
    for event in events:
        cal.add_component(_event_to_ical_event(event, request))

    response = HttpResponse(cal.to_ical(), content_type="text/calendar")
    cache.set(cache_key, response, 60 * 60 * 24)
    return response


@login_required
def user_profile(request: HttpRequest) -> HttpResponse:
    template_name = "user/profile.html"
    context = {"user": request.user}
    return render(request, template_name, context)


# Set for accounts created without the signup form (e.g. via Switch edu-ID) to ask
# the user to review their profile, until they have saved it once.
PROFILE_REVIEW_SESSION_KEY = "profile_review"


@method_decorator(login_required, name="dispatch")
class ProfileView(FormView):
    template_name = "courses/auth/profile.html"
    form_class = UserEditForm

    success_url = reverse_lazy("edit_profile")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_initial(self) -> dict:
        initial = create_initial_from_user(self.request.user)
        return initial

    def get_context_data(self, **kwargs) -> dict:
        # Call the base implementation first to get a context
        context = super().get_context_data(**kwargs)

        user = self.request.user
        context["is_teacher"] = user.profile.is_teacher()
        context["is_board_member"] = user.profile.is_board_member()
        context["is_profile_complete"] = user.profile.is_complete()
        context["profile_missing_values"] = user.profile.missing_values()
        context["is_profile_review"] = bool(
            self.request.session.get(PROFILE_REVIEW_SESSION_KEY)
        )
        return context

    def form_valid(self, form) -> HttpResponse:
        services.update_user(self.request.user, form.cleaned_data)
        self.request.session.pop(PROFILE_REVIEW_SESSION_KEY, None)
        return super().form_valid(form)


@login_required
def change_password(request: HttpRequest) -> HttpResponse:
    # Accounts created with Switch edu-ID have no password to confirm.
    form_class = (
        PasswordChangeForm if request.user.has_usable_password() else SetPasswordForm
    )
    success = True
    initial = True
    if request.method == "POST":
        initial = False
        form = form_class(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)  # Important!
        else:
            success = False
    else:
        form = form_class(request.user)

    return render(
        request,
        "account/change_password.html",
        {
            "form": form,
            "success": success,
            "initial": initial,
        },
    )


@staff_member_required
def export_summary(request: HttpRequest) -> HttpResponse:
    from courses import services

    return services.export_summary("csv")


@staff_member_required
def export_summary_excel(request: HttpRequest) -> HttpResponse:
    from courses import services

    return services.export_summary("xlsx")


@staff_member_required
def export_offering_summary(request: HttpRequest, offering_id: int) -> HttpResponse:
    from courses import services

    return services.export_summary(
        "csv", [Offering.objects.filter(pk=offering_id).first()]
    )


@staff_member_required
def export_offering_summary_excel(
    request: HttpRequest, offering_id: int
) -> HttpResponse:
    from courses import services

    return services.export_summary(
        "xlsx", [Offering.objects.filter(pk=offering_id).first()]
    )


@login_required
def cancel_subscription_from_waiting_list(
    request: HttpRequest, subscription_id: int
) -> HttpResponse:
    from courses.services import reject_subscriptions

    subscribe: Subscribe = get_object_or_404(
        Subscribe, id=subscription_id, user=request.user
    )
    # e.g. an old tab, after the place was given or the sign-up cancelled
    if subscribe.state != SubscribeState.WAITING_LIST:
        return redirect("user_courses")

    subscriptions_to_reject = [subscribe]

    if subscribe.is_couple():
        partner_subscribe = subscribe.get_partner_subscription()
        if partner_subscribe.state != SubscribeState.WAITING_LIST:
            return redirect("user_courses")
        subscriptions_to_reject.append(partner_subscribe)

    reject_subscriptions(
        subscriptions=subscriptions_to_reject,
        reason=RejectionReason.USER_CANCELLED,
        send_email=True,
    )

    return render(
        request,
        "courses/subscription_cancellation_confirmation.html",
        {
            "course": subscribe.course,
            "couple": len(subscriptions_to_reject) > 1,
        },
    )


_LOGGED_VISIBILITIES = {
    RoomAccessCode.Visibility.RESPONSIBLE,
    RoomAccessCode.Visibility.STAFF,
}


@login_required
def reveal_room_access_code(request: HttpRequest, pk: int) -> JsonResponse:
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError, ValueError:
        return JsonResponse({"error": "Invalid request body"}, status=400)

    access_code = get_object_or_404(RoomAccessCode, pk=pk)

    if access_code.visibility not in _LOGGED_VISIBILITIES:
        return JsonResponse(
            {"error": "Code does not require reveal logging"}, status=400
        )

    from .templatetags.courses_tags import can_view_room_access_code

    course_id = body.get("course_id")
    event_id = body.get("event_id")

    if course_id is not None:
        course_or_event = get_object_or_404(Course, pk=int(course_id))
    elif event_id is not None:
        from events.models import Event

        course_or_event = get_object_or_404(Event, pk=int(event_id))
    else:
        return JsonResponse({"error": "Missing course_id or event_id"}, status=400)

    if course_id is not None:
        rooms = course_or_event.rooms
        upcoming = course_or_event.get_next_lesson_occurrence_by_date()
        code_date = upcoming.start.date() if upcoming else None
    else:
        rooms = [course_or_event.room]
        code_date = course_or_event.date
    belongs_here = access_code.room in rooms and any(
        access_code.room.get_access_codes(day).filter(pk=access_code.pk).exists()
        for day in (None, code_date)
    )

    if not belongs_here or not can_view_room_access_code(
        access_code, request.user, course_or_event
    ):
        return JsonResponse({"error": "Permission denied"}, status=403)

    RoomAccessCodeView.objects.create(user=request.user, access_code=access_code)

    return JsonResponse(
        {"code": access_code.code, "display_format": access_code.display_format}
    )

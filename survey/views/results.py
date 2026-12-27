from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render

from courses.models import Course, Offering

from ..models import Answer, Survey
from .changed_answers import show_or_hide_answer_on_post


@login_required
def results(request: HttpRequest, survey_id: int) -> HttpResponse:
    released = get_object_or_404(Survey, id=survey_id).teachers_allowed

    selected_course = None
    if request.GET.get("course_id"):
        selected_course = get_object_or_404(Course, id=request.GET["course_id"])

    if not request.user.is_staff and not (
        released and selected_course and request.user in selected_course.get_teachers()
    ):
        raise PermissionDenied

    # teachers may only hide what was said about their own course
    answers = Answer.objects.all()
    if not request.user.is_staff:
        answers = answers.filter(survey_instance__course=selected_course)
    show_or_hide_answer_on_post(request, answers)

    survey = (
        Survey.objects.filter(id=survey_id)
        .prefetch_related(
            "questiongroup_set",
            "questiongroup_set__translations",
            "questiongroup_set__question_set",
            "questiongroup_set__question_set__translations",
            "questiongroup_set__question_set__scale",
            "questiongroup_set__question_set__scale__translations",
            "questiongroup_set__question_set__choice_set",
            "questiongroup_set__question_set__choice_set__translations",
            "questiongroup_set__question_set__answers__survey_instance__course__room",
            "questiongroup_set__question_set__answers__survey_instance__course__type",
            "questiongroup_set__question_set__answers__survey_instance__course__teaching__teacher__profile",
        )
        .first()
    )

    offerings = (
        Offering.objects.filter(course__survey_instances__survey=survey)
        .distinct()
        .order_by("name")
        .all()
    )

    selected_offering = None

    if selected_course:
        selected_offering = selected_course.offering
    elif request.GET.get("offering_id"):
        selected_offering = get_object_or_404(Offering, id=request.GET["offering_id"])
    elif offerings.count() == 1:
        selected_offering = offerings.first()

    courses = []
    if selected_offering:
        courses = (
            selected_offering.course_set.filter(survey_instances__survey=survey)
            .distinct()
            .order_by("name")
            .all()
        )

    survey_instances = survey.survey_instances
    if selected_course:
        survey_instances = survey_instances.filter(course=selected_course)
    elif selected_offering:
        survey_instances = survey_instances.filter(course__offering=selected_offering)

    context = {
        "survey": survey,
        "offerings": offerings,
        "courses": courses,
        "selected_offering": selected_offering,
        "selected_course": selected_course,
        "survey_instances": survey_instances,
        "answers_count": survey_instances.filter(is_completed=True).count(),
    }
    return render(request, "survey/results.html", context=context)

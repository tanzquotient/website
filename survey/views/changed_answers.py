from collections import defaultdict
from datetime import UTC, datetime

import reversion
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import permission_required
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from reversion.models import Version

from courses.services.cache import invalidate_course_reviews_cache

from ..models import Answer


def show_or_hide_answer_on_post(request: HttpRequest, answers: QuerySet) -> None:
    """Hide or show one of the given answers. Callers decide who may do so."""
    answer_id = request.POST.get("answer", None)
    if answer_id:
        hide = "hide_answer" in request.POST
        comment = request.POST.get("comment", None)
        answer = get_object_or_404(answers, id=answer_id)
        if answer.hide_from_public_reviews != hide:
            with reversion.create_revision():
                answer.hide_from_public_reviews = hide
                answer.save()

                # delete all course reviews cache
                invalidate_course_reviews_cache()

                reversion.set_user(request.user)
                fallback_comment = (
                    "Answer was hidden." if hide else "Answer was made visible again."
                )
                reversion.set_comment(comment or fallback_comment)


@staff_member_required
@permission_required("survey.view_answer", raise_exception=True)
def changed_answers(request: HttpRequest) -> HttpResponse:
    show_or_hide_answer_on_post(request, Answer.objects.all())

    grouped_by_version = defaultdict(list)
    for version in (
        Version.objects.get_for_model(Answer)
        .exclude(revision__comment="Initial version.")
        .select_related("revision__user")
    ):
        answer = version.object
        if answer is None:
            continue
        grouped_by_version[answer].append((version.revision, version.field_dict))

    changed_answers = sorted(
        grouped_by_version.items(),
        key=lambda t: (
            t[0].survey_instance.last_update or datetime.min.replace(tzinfo=UTC)
        ),
        reverse=True,
    )

    return render(
        request,
        "survey/changed_answers.html",
        context={"changed_answers": changed_answers},
    )

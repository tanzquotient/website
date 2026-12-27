from django.db.models import Count, Q, TextField
from django.forms import Textarea
from django.urls import reverse
from django.utils.safestring import mark_safe
from parler.admin import (
    TranslatableAdmin,
    TranslatableStackedInline,
    TranslatableTabularInline,
)
from parler.forms import TranslatableModelForm
from reversion.admin import VersionAdmin

from courses.filters import SubscribeCourseListFilter, SubscribeOfferingListFilter
from survey.models import *

from .admin_actions import *


class SharedRelationsMixin:
    """Records picked here are used elsewhere too, so only adding is offered."""

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ("survey", "question_group", "scale"):
            formfield.widget.can_change_related = False
            formfield.widget.can_delete_related = False
        return formfield


class AnsweredQuestionForm(TranslatableModelForm):
    """Existing answers were given to this wording, so it can no longer change."""

    needs_text = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.is_answered():
            return

        for name in ("type", "scale", "public_review", "question_group"):
            if name in self.fields:
                self.fields[name].disabled = True

        # a language that is still missing can be added, existing wording stays
        for name in ("text", "note"):
            if name in self.fields and self.initial.get(name):
                self.fields[name].disabled = True

        # an empty translation would hide the other language's wording
        text = self.fields.get("text")
        if text and not text.disabled:
            translations = self.instance.translations.exclude(text=None)
            self.needs_text = translations.exclude(text="").exists()

    def clean(self):
        cleaned_data = super().clean()
        note_only = cleaned_data.get("note") and not cleaned_data.get("text")
        if self.needs_text and note_only:
            self.add_error("text", self.fields["text"].error_messages["required"])
        return cleaned_data

    def save(self, commit=True):
        if self.needs_text and not self.cleaned_data.get("text"):
            translations = self.instance._translations_cache[
                self.instance._parler_meta.root_model
            ]
            translation = translations.get(self.language_code)
            if translation is not None and translation.pk is None:
                del translations[self.language_code]
        return super().save(commit)


class AnsweredQuestionGroupForm(TranslatableModelForm):
    """Moving the group would take its answers along to another survey."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        pk = self.instance.pk
        if pk and Answer.objects.filter(question__question_group=pk).exists():
            if "survey" in self.fields:
                self.fields["survey"].disabled = True


def _master(obj):
    # parler passes the translation when a single language is being deleted
    return getattr(obj, "master", obj)


class QuestionGroupInline(TranslatableStackedInline):
    model = QuestionGroup
    extra = 0
    readonly_fields = ["questions"]
    fields = ["name", "title", "intro_text", "position", "questions"]
    formfield_overrides = {
        TextField: {
            "widget": Textarea({"rows": "2", "style": "width: 100% !important;"})
        },
    }

    @staticmethod
    def questions(instance) -> str:
        url = reverse("admin:survey_questiongroup_change", args=[instance.pk])
        return (
            mark_safe(
                f"""
        <div><strong><a href="{url}" target="_blank">&#x1F589; Edit Questions</a></strong></div>
        <div><strong>Currently:</strong> {", ".join([q.text for q in instance.question_set.all()]) or "---"}</div>
        """
            )
            if instance.pk
            else "Please save survey before editing questions"
        )


class QuestionInline(SharedRelationsMixin, TranslatableStackedInline):
    model = Question
    form = AnsweredQuestionForm
    extra = 0
    readonly_fields = ["choices"]
    fields = [
        "name",
        "type",
        "text",
        "note",
        "position",
        "choices",
        "scale",
        "public_review",
        "display",
    ]
    formfield_overrides = {
        TextField: {
            "widget": Textarea({"rows": "2", "style": "width: 100% !important;"})
        },
    }

    @staticmethod
    def choices(instance) -> str:
        url = reverse("admin:survey_question_change", args=[instance.pk])
        return mark_safe(
            f"""
        <div><strong><a href="{url}" target="_blank">&#x1F589; Edit Choices</a></strong></div>
        <div><strong>Currently:</strong> {", ".join([c.value for c in instance.choice_set.all()]) or "---"}</div>
        <div class="help">Only need for single/multiple choice questions</div>
        """
            if instance.pk
            else """
        Please save before editing choices.
        <div class="help">Only need for single/multiple choice questions</div>
        """
        )


class ChoiceInline(TranslatableTabularInline):
    model = Choice
    fields = ["value", "label", "position"]
    extra = 3

    # obj is the question the choices belong to
    def has_add_permission(self, request, obj=None) -> bool:
        if obj and obj.is_answered():
            return False
        return super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None) -> bool:
        if obj and obj.is_answered():
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        if obj and obj.is_answered():
            return False
        return super().has_delete_permission(request, obj)


@admin.register(Survey)
class SurveyAdmin(TranslatableAdmin):
    model = Survey
    list_display = ["name", "question_groups", "questions", "answers"]
    actions = [export_surveys_xlsx, copy_survey]
    inlines = [QuestionGroupInline]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                num_question_groups=Count("questiongroup", distinct=True),
                num_questions=Count("questiongroup__question", distinct=True),
                num_answers=Count(
                    "survey_instances",
                    filter=Q(survey_instances__is_completed=True),
                    distinct=True,
                ),
            )
        )

    @staticmethod
    def questions(instance: Survey) -> str:
        return f"{instance.num_questions} questions in total"

    @staticmethod
    def question_groups(instance: Survey) -> str:
        return f"{instance.num_question_groups} question group(s)"

    @staticmethod
    def answers(instance: Survey) -> str:
        return f"received {instance.num_answers} answers"


@admin.register(Question)
class QuestionAdmin(SharedRelationsMixin, TranslatableAdmin):
    list_display = ("id", "name", "type")
    model = Question
    form = AnsweredQuestionForm
    inlines = (ChoiceInline,)
    fieldsets = [
        (
            "Question Group Details",
            {
                "fields": [
                    "name",
                    "question_group",
                    "type",
                    "scale",
                    "display",
                    "position",
                    "text",
                    "note",
                ],
                "classes": ["collapse"],
            },
        )
    ]
    list_filter = ("question_group__survey",)

    def has_delete_permission(self, request, obj=None) -> bool:
        if obj and _master(obj).is_answered():
            return False
        return super().has_delete_permission(request, obj)


@admin.register(QuestionGroup)
class QuestionGroupAdmin(SharedRelationsMixin, TranslatableAdmin):
    model = QuestionGroup
    fieldsets = [
        (
            "Question Group Details",
            {
                "fields": ["name", "survey", "position", "title", "intro_text"],
                "classes": ["collapse"],
            },
        )
    ]
    form = AnsweredQuestionGroupForm
    inlines = (QuestionInline,)

    # deleting a translation of the group also deletes those of its questions
    def has_delete_permission(self, request, obj=None) -> bool:
        if (
            obj
            and Answer.objects.filter(question__question_group=_master(obj)).exists()
        ):
            return False
        return super().has_delete_permission(request, obj)


@admin.register(Scale)
class ScaleAdmin(TranslatableAdmin):
    model = Scale

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("translations")

    def has_change_permission(self, request, obj=None) -> bool:
        if obj and self._is_answered(obj):
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        if obj and self._is_answered(obj):
            return False
        return super().has_delete_permission(request, obj)

    @staticmethod
    def _is_answered(obj) -> bool:
        return Answer.objects.filter(question__scale=_master(obj)).exists()


@admin.register(SurveyInstance)
class SurveyInstanceAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "survey",
        "user",
        "course",
        "date",
        "url_expire_date",
        "last_update",
        "get_url",
    )
    model = SurveyInstance
    raw_id_fields = ("course",)
    show_full_result_count = False
    list_filter = (
        SubscribeOfferingListFilter,
        SubscribeCourseListFilter,
        "url_expire_date",
        "last_update",
    )

    actions = [let_url_expire_now]

    def has_expire_permission(self, request) -> bool:
        # the page itself is read-only, so has_change_permission cannot be used
        return request.user.has_perm("survey.change_surveyinstance")

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("survey", "user", "course__offering")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(Answer)
class AnswerAdmin(VersionAdmin):
    list_display = ("id", "survey_instance", "question", "value")
    model = Answer
    raw_id_fields = ("question", "survey_instance")
    show_full_result_count = False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "survey_instance__survey",
                "survey_instance__user",
                "survey_instance__course__offering",
                "question",
            )
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

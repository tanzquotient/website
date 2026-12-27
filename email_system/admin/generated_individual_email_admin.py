from typing import Any

from django.contrib import admin
from django.contrib.admin import ModelAdmin
from django.db.models import QuerySet
from django.http.request import HttpRequest
from django.utils import timezone
from post_office.models import Email

from email_system.models import GeneratedIndividualEmail


@admin.register(GeneratedIndividualEmail)
class GeneratedIndividualEmailAdmin(ModelAdmin):
    model = GeneratedIndividualEmail

    list_display = ["subject", "to", "source", "status", "last_updated"]
    list_filter = ["email__status", "source"]
    search_fields = ["email__to", "email__subject"]
    actions = []

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        return super().get_queryset(request).select_related("email")

    def subject(self, obj):
        return obj.email.subject

    def to(self, obj):
        return obj.email.to

    # reached through the sent count of a group email
    def get_model_perms(self, request: HttpRequest) -> dict:
        return {}

    def has_add_permission(self, request: HttpRequest):
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any | None = None):
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: Any | None = None
    ) -> bool:
        return False

    def status(self, generated_individual_email: GeneratedIndividualEmail) -> str:
        return Email.STATUS_CHOICES[generated_individual_email.email.status][1]

    def last_updated(self, generated_individual_email: GeneratedIndividualEmail) -> str:
        return timezone.localtime(
            generated_individual_email.email.last_updated
        ).strftime("%d %b %Y %H:%M:%S")

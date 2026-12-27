from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from parler.admin import TranslatableAdmin
from post_office.models import STATUS as EmailStatus

from courses.admin import remove_related_buttons

from email_system.admin.admin_actions import (
    copy_emails_admin_action,
)
from email_system.models import GroupEmail


@admin.register(GroupEmail)
class GroupEmailAdmin(TranslatableAdmin):
    model = GroupEmail

    list_display = [
        "subject",
        "target_group",
        "schedule_send",
    ]
    list_filter = ["target_group"]
    search_fields = ["target_group__name"]
    actions = [copy_emails_admin_action]
    fields = [
        "target_group",
        "reply_to",
        "schedule_send",
        "dispatched_at",
        "status",
        "include_unsubscribe",
        "subject",
        "message",
    ]
    readonly_fields = ["dispatched_at", "status"]

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        return (
            super()
            .get_queryset(request)
            .select_related("target_group")
            .prefetch_related("translations")
        )

    def has_change_permission(self, request, obj: GroupEmail | None = None):
        if obj is not None and obj.is_dispatched():
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj: GroupEmail | None = None):
        # a sent email is the record of what went out
        # parler passes the translation when a single language is deleted
        if obj is not None and getattr(obj, "master", obj).is_dispatched():
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        # would skip the check for sent emails
        actions.pop("delete_selected", None)
        return actions

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "target_group":
            remove_related_buttons(formfield)
        elif db_field.name == "reply_to":
            # new addresses can be added here, existing ones are shared
            formfield.widget.can_change_related = False
            formfield.widget.can_delete_related = False
        return formfield

    def dispatched_at(self, group_email: GroupEmail) -> str | None:
        if not group_email.is_dispatched():
            return None
        return timezone.localtime(
            group_email.generated_emails.first().email.created
        ).strftime("%d %b %Y %H:%M:%S")

    def status(self, group_email: GroupEmail) -> str | None:
        if not group_email.is_dispatched():
            return None
        generated_emails = group_email.generated_emails
        sent = generated_emails.filter(email__status=EmailStatus.sent).count()
        return format_html(
            '<a href="{}?source__id__exact={}">{}/{} sent</a>',
            reverse("admin:email_system_generatedindividualemail_changelist"),
            group_email.pk,
            sent,
            generated_emails.count(),
        )

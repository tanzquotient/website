from django.contrib import admin, messages
from django.shortcuts import redirect
from post_office.admin import AttachmentAdmin, EmailAdmin, LogAdmin
from post_office.models import Attachment, Email, Log


class ReadOnlyMixin:
    """The record of what was sent stays as it is, for superusers too."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyEmailAdmin(ReadOnlyMixin, EmailAdmin):
    # the requeue action stays, and resending does not need the change permission
    def resend(self, request, pk):
        instance = self._get_object_or_deny(request, pk, "view")
        instance.dispatch()
        messages.info(request, "Email has been sent again")
        return redirect("admin:post_office_email_change", instance.pk)


class ShownOnTheEmailMixin(ReadOnlyMixin):
    def get_model_perms(self, request):
        return {}


class ReadOnlyAttachmentAdmin(ShownOnTheEmailMixin, AttachmentAdmin):
    pass


class ReadOnlyLogAdmin(ShownOnTheEmailMixin, LogAdmin):
    pass


for model, model_admin in (
    (Email, ReadOnlyEmailAdmin),
    (Attachment, ReadOnlyAttachmentAdmin),
    (Log, ReadOnlyLogAdmin),
):
    admin.site.unregister(model)
    admin.site.register(model, model_admin)

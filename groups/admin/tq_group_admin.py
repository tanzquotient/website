# Define a new Group admin
import contextlib

from django.contrib import admin
from django.contrib.admin.exceptions import NotRegistered
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.contrib.auth.admin import GroupAdmin
from django.contrib.auth.models import Group, User
from django.forms import ModelForm, ModelMultipleChoiceField

from groups.definitions import GroupDefinitions

from .admin_actions import duplicate_groups, update_groups


class GroupForm(ModelForm):
    users = ModelMultipleChoiceField(
        label="Users",
        queryset=User.objects.all(),
        required=False,
        widget=FilteredSelectMultiple("users", is_stacked=False),
    )

    class Meta:
        model = Group
        exclude = ()  # since Django 1.8 this is needed
        widgets = {
            "permissions": FilteredSelectMultiple("permissions", is_stacked=False),
        }


class TQGroupAdmin(GroupAdmin):
    actions = list(GroupAdmin.actions) + [update_groups, duplicate_groups]
    form = GroupForm
    change_form_template = "admin/groups/group_change_form.html"

    @staticmethod
    def _is_active_teachers(obj) -> bool:
        return obj is not None and obj.name == GroupDefinitions.ACTIVE_TEACHERS.name

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        if self._is_active_teachers(obj) or not self.has_change_permission(
            request, obj
        ):
            fields.remove("users")
        return fields

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        extra_context = {
            **(extra_context or {}),
            "is_active_teachers": self._is_active_teachers(obj),
        }
        return super().change_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        # save first to obtain id
        super(GroupAdmin, self).save_model(request, obj, form, change)
        if self._is_active_teachers(obj):
            return
        obj.user_set.clear()
        for user in form.cleaned_data["users"]:
            obj.user_set.add(user)

    def get_form(self, request, obj=None, **kwargs):
        if obj:
            self.form.base_fields["users"].initial = [o.pk for o in obj.user_set.all()]
        else:
            self.form.base_fields["users"].initial = []
        return GroupForm

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


# Re-register GroupAdmin
with contextlib.suppress(NotRegistered):
    admin.site.unregister(Group)
admin.site.register(Group, TQGroupAdmin)

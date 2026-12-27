# Define a new Group admin
import contextlib

from django.contrib import admin
from django.contrib.admin.exceptions import NotRegistered
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.contrib.auth.admin import GroupAdmin
from django.contrib.auth.models import Group, User
from django.forms import ModelForm, ModelMultipleChoiceField
from django.utils.html import format_html, format_html_join

from groups.definitions import GroupDefinitions
from tq_website.user_label import user_label

from .admin_actions import duplicate_groups, update_groups

USER_ORDER = ("first_name", "last_name", "username")


class MemberChoiceField(ModelMultipleChoiceField):
    def label_from_instance(self, user):
        return user_label(user)


class GroupForm(ModelForm):
    users = MemberChoiceField(
        label="Users",
        queryset=User.objects.order_by(*USER_ORDER),
        required=False,
        widget=FilteredSelectMultiple("users", is_stacked=False),
    )

    class Meta:
        model = Group
        exclude = ()  # since Django 1.8 this is needed
        widgets = {
            "permissions": FilteredSelectMultiple("permissions", is_stacked=False),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["users"].initial = self.instance.user_set.all()


class TQGroupAdmin(GroupAdmin):
    """change_group edits everything, change_group_members only the members."""

    actions = list(GroupAdmin.actions) + [update_groups, duplicate_groups]
    form = GroupForm
    change_form_template = "admin/groups/group_change_form.html"

    @staticmethod
    def _is_active_teachers(obj) -> bool:
        return obj is not None and obj.name == GroupDefinitions.ACTIVE_TEACHERS.name

    @staticmethod
    def _is_automatic(obj) -> bool:
        """Membership follows a rule, so the next group update undoes any edit."""
        return obj is not None and any(
            definition.name == obj.name and not definition.is_manual()
            for definition in GroupDefinitions.DEFINITIONS
        )

    @staticmethod
    def _may_edit_group(request) -> bool:
        return request.user.has_perm("auth.change_group")

    def _replaced_fields(self, request, obj) -> dict[str, str]:
        """Form fields shown as a read-only list instead."""
        replaced = {}
        if obj is not None and not self._may_edit_group(request):
            replaced["permissions"] = "permission_list"
        if self._is_automatic(obj):
            replaced["users"] = "members"
        return replaced

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        for field, replacement in self._replaced_fields(request, obj).items():
            # already appended as a readonly field, move it to the field's place
            fields.remove(replacement)
            fields[fields.index(field)] = replacement
        if "users" in fields and (
            self._is_active_teachers(obj)
            or not self.has_change_permission(request, obj)
        ):
            fields.remove("users")
        return fields

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return [*fields, *self._replaced_fields(request, obj).values()]

    @staticmethod
    def _scrollable_list(labels):
        return format_html(
            '<div style="max-height: 20em; overflow-y: auto">{}</div>',
            format_html_join("", "<div>{}</div>", ((label,) for label in labels)),
        )

    @admin.display(description="Members (managed automatically)")
    def members(self, obj):
        users = obj.user_set.order_by(*USER_ORDER)
        return self._scrollable_list(user_label(user) for user in users)

    @admin.display(description="Permissions")
    def permission_list(self, obj):
        permissions = obj.permissions.select_related("content_type")
        return self._scrollable_list(permissions) if permissions else "-"

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        extra_context = {
            **(extra_context or {}),
            "is_active_teachers": self._is_active_teachers(obj),
        }
        return super().change_view(request, object_id, form_url, extra_context)

    # adding and deleting groups follows the usual add_group and delete_group
    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) or self._manages_members(
            request
        )

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) or self._manages_members(
            request
        )

    @staticmethod
    def _manages_members(request) -> bool:
        return request.user.has_perm("groups.change_group_members")

    def save_model(self, request, obj, form, change):
        # save first to obtain id
        super(GroupAdmin, self).save_model(request, obj, form, change)
        if self._is_active_teachers(obj) or self._is_automatic(obj):
            return
        obj.user_set.clear()
        for user in form.cleaned_data["users"]:
            obj.user_set.add(user)

    def get_form(self, request, obj=None, **kwargs):
        if obj is None or self._may_edit_group(request):
            return GroupForm

        class MembersOnlyGroupForm(GroupForm):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.fields["name"].disabled = True
                # without the field, saving cannot touch the permissions
                del self.fields["permissions"]

        return MembersOnlyGroupForm


# Re-register GroupAdmin
with contextlib.suppress(NotRegistered):
    admin.site.unregister(Group)
admin.site.register(Group, TQGroupAdmin)

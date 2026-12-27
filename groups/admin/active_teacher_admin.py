from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _

from groups.admin.tq_user_admin import UserFullNameAdminMixin
from groups.models import ActiveTeacher
from groups.services.active_teachers import add_manually, remove_members


@admin.register(ActiveTeacher)
class ActiveTeacherAdmin(UserFullNameAdminMixin, admin.ModelAdmin):
    list_display = ["name", "email", "last_login", "added"]
    search_fields = ["user__first_name", "user__last_name", "user__email"]
    list_select_related = ["user", "manually_added_by"]
    ordering = ["user__first_name", "user__last_name"]
    autocomplete_fields = ["user"]

    def get_model_perms(self, request) -> dict:
        # Hidden from the admin index and sidebar, the group page links here
        return {}

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    @admin.display(description=_("Name"), ordering="user__first_name")
    def name(self, member: ActiveTeacher) -> str:
        return str(member)

    @admin.display(description=_("Email"), ordering="user__email")
    def email(self, member: ActiveTeacher) -> str:
        return member.user.email

    @admin.display(description=_("Last login"), ordering="user__last_login")
    def last_login(self, member: ActiveTeacher):
        return member.user.last_login

    @admin.display(description=_("Added"), ordering="manually_added_at")
    def added(self, member: ActiveTeacher) -> str:
        if member.manually_added_at is None:
            return _("Automatically")
        if member.manually_added_by is None:
            return _("Manually")
        return _("Manually by %(name)s") % {
            "name": member.manually_added_by.get_full_name()
        }

    def save_model(self, request, obj, form, change) -> None:
        add_manually(obj, added_by=request.user)

    def delete_model(self, request, obj) -> None:
        self.delete_queryset(request, ActiveTeacher.objects.filter(pk=obj.pk))

    def delete_queryset(self, request, queryset) -> None:
        returning = remove_members(queryset)
        if returning:
            names = ", ".join(user.get_full_name() for user in returning)
            self.message_user(
                request,
                _(
                    "Currently teaching, so they will be added again at the next "
                    "group update: %(names)s"
                )
                % {"names": names},
                messages.WARNING,
            )

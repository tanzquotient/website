from django.contrib import admin
from parler.admin import TranslatableAdmin

from partners.models.partner import Partner


@admin.register(Partner)
class PartnerAdmin(TranslatableAdmin):
    model = Partner

    list_display = ["name", "url", "active"]
    list_filter = ["active"]
    search_fields = ["name"]

    def has_delete_permission(self, request, obj=None):
        # deleting would silently remove the partner from its courses
        if obj and not hasattr(obj, "master") and obj.courses.exists():
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        # would skip the check for partners with courses
        actions.pop("delete_selected", None)
        return actions

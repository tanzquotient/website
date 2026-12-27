from django.contrib import admin
from parler.admin import TranslatableAdmin

from organisation.models import Function


class UserInline(admin.TabularInline):
    model = Function.users.through
    raw_id_fields = ("user",)
    extra = 0
    verbose_name_plural = "Members (adding someone makes them a Board member and lists them on the website)"


@admin.register(Function)
class FunctionAdmin(TranslatableAdmin):
    list_display = (
        "name",
        "email",
        "names",
    )
    inlines = (UserInline,)
    exclude = ("users",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("translations", "users")

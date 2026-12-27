from django.contrib import admin

from groups.services import duplicate_groups as service_duplicate_groups
from groups.services import update_groups as service_update_groups


@admin.action(description="Update groups", permissions=["change"])
def update_groups(modeladmin, request, queryset):
    service_update_groups(queryset=queryset)


@admin.action(description="Duplicate groups", permissions=["add"])
def duplicate_groups(modeladmin, request, queryset):
    service_duplicate_groups(queryset=queryset)

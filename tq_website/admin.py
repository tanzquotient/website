from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from django.contrib import admin
from django.contrib.sites.admin import SiteAdmin
from django.contrib.sites.models import Site
from django_celery_beat.admin import (
    ClockedScheduleAdmin,
    CrontabScheduleAdmin,
    IntervalScheduleAdmin,
    PeriodicTaskAdmin,
    SolarScheduleAdmin,
)
from django_celery_beat.models import (
    ClockedSchedule,
    CrontabSchedule,
    IntervalSchedule,
    PeriodicTask,
    SolarSchedule,
)


class TQPeriodicTaskAdmin(PeriodicTaskAdmin):
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ("interval", "crontab", "solar", "clocked"):
            # new schedules can be added here, existing ones are shared by tasks
            formfield.widget.can_change_related = False
            formfield.widget.can_delete_related = False
        return formfield


class UnusedScheduleDeletionMixin:
    def has_delete_permission(self, request, obj=None):
        # deleting a schedule takes every task that uses it with it
        if obj and obj.periodictask_set.exists():
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        # would skip the check for schedules in use
        actions.pop("delete_selected", None)
        return actions


class TQClockedScheduleAdmin(UnusedScheduleDeletionMixin, ClockedScheduleAdmin):
    pass


class TQCrontabScheduleAdmin(UnusedScheduleDeletionMixin, CrontabScheduleAdmin):
    pass


class TQIntervalScheduleAdmin(UnusedScheduleDeletionMixin, IntervalScheduleAdmin):
    pass


class TQSolarScheduleAdmin(UnusedScheduleDeletionMixin, SolarScheduleAdmin):
    pass


for model, model_admin in (
    (PeriodicTask, TQPeriodicTaskAdmin),
    (ClockedSchedule, TQClockedScheduleAdmin),
    (CrontabSchedule, TQCrontabScheduleAdmin),
    (IntervalSchedule, TQIntervalScheduleAdmin),
    (SolarSchedule, TQSolarScheduleAdmin),
):
    admin.site.unregister(model)
    admin.site.register(model, model_admin)

# no social login provider is installed and the edu-ID login has its own tables
for model in (SocialAccount, SocialApp, SocialToken):
    admin.site.unregister(model)


class TQSiteAdmin(SiteAdmin):
    # the CMS pages belong to the one site there is
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.unregister(Site)
admin.site.register(Site, TQSiteAdmin)

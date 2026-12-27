from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class GroupsConfig(AppConfig):
    name = "groups"
    verbose_name = _("Groups")

    def ready(self):
        # removes admins of other apps, which are all registered by now
        from allauth.account.models import EmailAddress
        from cms.models import PageUser, PageUserGroup
        from django.contrib import admin
        from django_celery_results.models import GroupResult, TaskResult

        from groups.admin.cms_permissions import restrict_page_permissions_to_groups

        restrict_page_permissions_to_groups()

        # second, unused way to edit users and groups
        admin.site.unregister(PageUser)
        admin.site.unregister(PageUserGroup)

        # failed tasks are reported to Sentry
        admin.site.unregister(TaskResult)
        admin.site.unregister(GroupResult)

        # only edited through the inline on the user page
        admin.site.unregister(EmailAddress)

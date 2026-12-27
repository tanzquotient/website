from django.contrib.auth.models import Group
from django.utils.translation import gettext_lazy as _


class GroupMembership(Group):
    """Only carries the permission to manage members without editing the group."""

    class Meta:
        proxy = True
        default_permissions = ()
        permissions = [("change_group_members", _("Can add and remove group members"))]

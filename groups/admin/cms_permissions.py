"""CMS page permissions can only be given to groups, not to single users."""

from cms.admin.forms import (
    GlobalPagePermissionAdminForm,
    PagePermissionInlineAdminForm,
    ViewRestrictionInlineAdminForm,
)
from cms.admin.permissionadmin import (
    GlobalPagePermissionAdmin,
    PagePermissionInlineAdmin,
    ViewRestrictionInlineAdmin,
)
from django.forms import HiddenInput


class GroupOnlyMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # the CMS forms rely on the field being there, so it is only switched off
        self.fields["user"].widget = HiddenInput()
        self.fields["user"].disabled = True
        self.fields["group"].required = True


def restrict_page_permissions_to_groups() -> None:
    for admin_class, form in [
        (GlobalPagePermissionAdmin, GlobalPagePermissionAdminForm),
        (PagePermissionInlineAdmin, PagePermissionInlineAdminForm),
        (ViewRestrictionInlineAdmin, ViewRestrictionInlineAdminForm),
    ]:
        admin_class.form = type(f"GroupOnly{form.__name__}", (GroupOnlyMixin, form), {})

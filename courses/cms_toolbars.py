from cms.toolbar_base import CMSToolbar
from cms.toolbar_pool import toolbar_pool
from django.urls import reverse
from django.utils.translation import gettext_lazy as _


@toolbar_pool.register
class CoursesToolbar(CMSToolbar):
    def _can_open(self, app: str, model: str) -> bool:
        user = self.request.user
        return user.has_perm(f"{app}.view_{model}") or user.has_perm(
            f"{app}.change_{model}"
        )

    def populate(self):
        menu = self.toolbar.get_or_create_menu("courses-app", _("Courses"))
        if self._can_open("courses", "offering"):
            url = reverse("admin:courses_offering_changelist")
            menu.add_sideframe_item(_("Offerings"), url=url)
        if self._can_open("courses", "course"):
            url = reverse("admin:courses_course_changelist")
            menu.add_sideframe_item(_("All Courses"), url=url)
        if self._can_open("courses", "subscribe"):
            url = reverse("admin:courses_subscribe_changelist")
            menu.add_sideframe_item(_("Subscriptions"), url=url)

        menu.add_break("courses-break")

        if self._can_open("courses", "coursetype"):
            url = reverse("admin:courses_coursetype_changelist")
            menu.add_sideframe_item(_("Course types"), url=url)
        if self._can_open("courses", "style"):
            url = reverse("admin:courses_style_changelist")
            menu.add_sideframe_item(_("Styles"), url=url)
        if self._can_open("courses", "period"):
            url = reverse("admin:courses_period_changelist")
            menu.add_sideframe_item(_("Periods"), url=url)
        if self._can_open("courses", "room"):
            url = reverse("admin:courses_room_changelist")
            menu.add_sideframe_item(_("Rooms"), url=url)

        menu = self.toolbar.get_or_create_menu("tools", _("Tools"))
        if self.request.user.has_perm("auth.delete_user"):
            url = reverse("duplicate_users")
            menu.add_modal_item(_("Merge duplicate users"), url=url)
        url = reverse("confirmation_check")
        menu.add_modal_item(_("Check confirmations"), url=url)

from cms.toolbar_base import CMSToolbar
from cms.toolbar_pool import toolbar_pool
from django.urls import reverse
from django.utils.translation import gettext_lazy as _


@toolbar_pool.register
class EventsToolbar(CMSToolbar):
    def _can_open(self, app: str, model: str) -> bool:
        user = self.request.user
        return user.has_perm(f"{app}.view_{model}") or user.has_perm(
            f"{app}.change_{model}"
        )

    def populate(self) -> None:
        menu = self.toolbar.get_or_create_menu("events-app", _("Events"))
        if self._can_open("events", "event"):
            url = reverse("admin:events_event_changelist")
            menu.add_sideframe_item(_("Events"), url=url)
        if self.request.user.has_perm("events.add_eventregistration"):
            url = reverse("admin:events_eventregistration_changelist")
            menu.add_sideframe_item(_("Event Registrations"), url=url)
        if self._can_open("events", "eventcategory"):
            url = reverse("admin:events_eventcategory_changelist")
            menu.add_sideframe_item(_("Event Categories"), url=url)

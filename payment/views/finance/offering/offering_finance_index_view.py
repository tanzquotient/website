from django.contrib.auth.mixins import PermissionRequiredMixin
from django.views.generic import TemplateView

from payment.permissions import can_view_offering_finance


class OfferingFinanceIndexView(PermissionRequiredMixin, TemplateView):
    template_name = "finance/offering/index.html"

    def has_permission(self) -> bool:
        return can_view_offering_finance(self.request.user)

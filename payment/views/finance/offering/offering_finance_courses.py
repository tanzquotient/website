from django.contrib.auth.mixins import PermissionRequiredMixin
from django.shortcuts import get_object_or_404
from django.views.generic import TemplateView

from courses.models import Offering
from payment.permissions import can_view_offering_finance


class OfferingFinanceCourses(PermissionRequiredMixin, TemplateView):
    template_name = "finance/offering/courses/index.html"

    def has_permission(self) -> bool:
        return can_view_offering_finance(self.request.user)

    def get_context_data(self, **kwargs: dict) -> dict:
        context = super().get_context_data(**kwargs)
        context["active"] = "courses"
        context["offering"] = get_object_or_404(Offering, id=kwargs["offering"])
        return context

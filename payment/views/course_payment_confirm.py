from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.generic import FormView

from courses.models import PaymentMethod, Subscribe

from .teachers_of_course_only import TeacherOfCourseOnly


class CoursePaymentConfirm(FormView, TeacherOfCourseOnly):
    template_name = "payment/courses/confirm.html"
    form_class = forms.Form

    def get_subscription(self) -> Subscribe:
        return get_object_or_404(
            Subscribe, usi=self.kwargs["usi"], course_id=self.kwargs["course"]
        )

    def get_context_data(self, **kwargs):
        subscription = self.get_subscription()

        context = super().get_context_data(**kwargs)
        context["subscription"] = subscription
        return context

    def form_valid(self, form):
        self.success_url = reverse(
            "payment:coursepayment_detail", kwargs={"course": self.kwargs["course"]}
        )
        subscription = self.get_subscription()

        # redirect and show message
        if subscription.mark_as_paid(PaymentMethod.COURSE, self.request.user):
            messages.add_message(
                self.request,
                messages.SUCCESS,
                "USI " + self.kwargs["usi"] + _(" successfully marked as paid."),
            )

        return super().form_valid(form)

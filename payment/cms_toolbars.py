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
        menu = self.toolbar.get_or_create_menu("payment", _("Payment"))
        if self._can_open("courses", "voucher"):
            url = reverse("admin:courses_voucher_changelist")
            menu.add_sideframe_item(_("Voucher"), url=url)
        if self._can_open("courses", "voucherpurpose"):
            url = reverse("admin:courses_voucherpurpose_changelist")
            menu.add_sideframe_item(_("Voucher purposes"), url=url)
        if self.request.user.has_perm("courses.add_voucher"):
            url = reverse("courses:voucher_generation")
            menu.add_sideframe_item(_("Generate multiple vouchers"), url=url)
        menu.add_break("payment-break")
        if self.request.user.has_perm("payment.view_payment"):
            url = reverse("admin:payment_payment_changelist")
            menu.add_sideframe_item(_("Online Payments"), url=url)
        if self.request.user.has_perm("payment.view_subscriptionpayment"):
            url = reverse("admin:payment_subscriptionpayment_changelist")
            menu.add_sideframe_item(_("Subscription Payments"), url=url)

from django.http import HttpRequest
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _

from courses.models import Subscribe, SubscribeState, Voucher
from email_system.services import send_email
from payment.forms import VoucherForm
from payment.models import PayrexxGateway
from payment.services.payrexx import compute_gross
from tq_website import settings


def subscription_payment_view(request: HttpRequest, usi: str):
    subscription = get_object_or_404(Subscribe, usi=usi)

    # Get form
    voucher_form_date = request.POST if request.method == "POST" else None
    voucher_form = VoucherForm(data=voucher_form_date)

    # In case there is a remainder after applying the voucher
    voucher_for_remainder = None
    voucher_applied = False

    # Apply voucher
    if request.user and not request.user.is_anonymous:
        user = request.user
    else:
        user = subscription.user
    if voucher_form.is_valid():
        if subscription.state in SubscribeState.TO_PAY_STATES:
            voucher = Voucher.objects.get(key=voucher_form.cleaned_data["voucher_code"])
            voucher_for_remainder = voucher.apply_to(subscription, user)[1]
            voucher.refresh_from_db()
            voucher_applied = voucher.used
            voucher_form = VoucherForm()
        else:
            voucher_form.add_error(
                "voucher_code",
                _("Vouchers cannot be redeemed for this subscription."),
            )

    if voucher_for_remainder:
        email_context = {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "voucher_key": voucher_for_remainder.key,
            "voucher_url": voucher_for_remainder.pdf_file.url,
        }
        send_email(
            to=user.email,
            reply_to=settings.EMAIL_ADDRESS_COURSE_SUBSCRIPTIONS,
            template="voucher",
            context=email_context,
            attachments={"Voucher.pdf": voucher_for_remainder.pdf_file.file},
        )

    net = subscription.open_amount()
    card_gross = compute_gross(subscription, "card")
    twint_gross = compute_gross(subscription, "twint")

    can_pay = subscription.state in SubscribeState.TO_PAY_STATES
    latest_checkout = subscription.payrexx_gateways.first()
    context = {
        "subscription": subscription,
        "can_pay": can_pay,
        "payrexx_error": "payrexx_error" in request.GET,
        # Back from the checkout before the webhook has arrived
        "payrexx_processing": can_pay
        and "payrexx_success" in request.GET
        and latest_checkout is not None
        and latest_checkout.status == PayrexxGateway.PENDING,
        "voucher_form": voucher_form,
        "voucher_for_remainder": voucher_for_remainder,
        "voucher_applied": voucher_applied,
        "payment_account": settings.PAYMENT_ACCOUNT["default"],
        "finance_email": settings.EMAIL_ADDRESS_FINANCES,
        "payrexx_card_amount": card_gross,
        "payrexx_card_fee": card_gross - net,
        "payrexx_twint_amount": twint_gross,
        "payrexx_twint_fee": twint_gross - net,
    }

    return render(request, "payment/subscription/index.html", context)

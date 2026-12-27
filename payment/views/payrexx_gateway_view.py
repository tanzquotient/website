import logging
from datetime import timedelta

import requests
from django.http import HttpRequest, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone

from courses.models import Subscribe, SubscribeState
from payment.models import PayrexxGateway
from payment.services.payrexx import (
    GATEWAY_VALIDITY_MINUTES,
    compute_gross,
    create_gateway,
)

log = logging.getLogger(__name__)

VALID_METHODS = {PayrexxGateway.METHOD_CARD, PayrexxGateway.METHOD_TWINT}


def payrexx_gateway_view(request: HttpRequest, usi: str, method: str):
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")

    if method not in VALID_METHODS:
        return HttpResponseBadRequest(f"Invalid payment method: {method!r}")

    subscription = get_object_or_404(Subscribe, usi=usi)

    if not subscription.course.payrexx_enabled:
        return HttpResponseBadRequest(
            "Payrexx payments are not enabled for this course."
        )

    if subscription.state not in SubscribeState.TO_PAY_STATES:
        return HttpResponseBadRequest("This subscription cannot be paid.")

    if not subscription.open_amount() > 0:
        return HttpResponseBadRequest("No outstanding balance.")

    pending = PayrexxGateway.objects.filter(
        subscription=subscription,
        payment_method=method,
        status=PayrexxGateway.PENDING,
    )

    # Reuse a link only while it is still valid and charges the current amount.
    # The margin leaves time to complete the payment.
    reusable_since = timezone.now() - timedelta(minutes=GATEWAY_VALIDITY_MINUTES - 10)
    existing = pending.filter(
        gross_amount=compute_gross(subscription, method),
        created_at__gt=reusable_since,
    ).first()
    if existing:
        log.info(
            "Reusing existing pending Payrexx gateway %s for subscription %s",
            existing.gateway_id,
            usi,
        )
        return redirect(existing.link)

    payment_page_url = request.build_absolute_uri(
        reverse("payment:subscription_payment", args=[usi])
    )

    try:
        link, gateway_id, gross = create_gateway(
            subscription,
            method,
            success_url=payment_page_url,
            cancel_url=payment_page_url,
        )
    except requests.RequestException, ValueError, KeyError, IndexError:
        log.exception("Payrexx gateway creation failed for subscription %s", usi)
        return redirect(f"{payment_page_url}?payrexx_error=1")

    pending.update(status=PayrexxGateway.EXPIRED)
    PayrexxGateway.objects.create(
        subscription=subscription,
        payment_method=method,
        gateway_id=gateway_id,
        link=link,
        gross_amount=gross,
        status=PayrexxGateway.PENDING,
    )
    log.info(
        "Created Payrexx gateway %s for subscription %s (%s)", gateway_id, usi, method
    )
    return redirect(link)

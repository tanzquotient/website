"""
Payrexx webhook handler.

Payrexx POSTs a JSON payload to this endpoint when a transaction status changes
(the webhook has to be configured with content type JSON). We verify the
signature and hand the transaction to the settlement service.

If retries are enabled for the webhook (they have to be), Payrexx repeats a
failed delivery up to 10 times, so booking a transaction is idempotent.
"""

import json
import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from payment.services.payrexx import verify_webhook_signature
from payment.services.payrexx_settlement import (
    UnusableNotification,
    process_transaction,
)

log = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def payrexx_webhook_view(request: HttpRequest) -> HttpResponse:
    body = request.body
    signature = request.headers.get("X-Webhook-Signature", "")

    if not verify_webhook_signature(body, signature):
        log.warning("Payrexx webhook: invalid signature")
        return HttpResponse(status=400)

    try:
        payload = json.loads(body)
    except ValueError:
        log.warning("Payrexx webhook: malformed JSON")
        return HttpResponse(status=400)

    if not isinstance(payload, dict):
        log.warning("Payrexx webhook: unexpected JSON")
        return HttpResponse(status=400)

    # Payrexx wraps the transaction data under "transaction"
    data = payload.get("transaction") or payload.get("Transaction")
    if not isinstance(data, dict) or data.get("id") is None:
        log.info("Payrexx webhook: no transaction object, ignoring")
        return HttpResponse(status=200)

    log.info(
        "Payrexx webhook: transaction_id=%s status=%s mode=%s",
        data["id"],
        data.get("status"),
        data.get("mode"),
    )

    if data.get("mode") == "TEST" and not settings.PAYREXX["allow_test_payments"]:
        log.warning("Payrexx webhook: ignoring test transaction %s", data["id"])
        return HttpResponse(status=200)

    try:
        process_transaction(data)
    except UnusableNotification as error:
        log.error("Payrexx webhook: %s", error)
        return HttpResponse(status=409)
    return HttpResponse(status=200)

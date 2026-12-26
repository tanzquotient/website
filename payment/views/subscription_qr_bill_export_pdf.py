from tempfile import TemporaryFile

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404

from courses.models import Subscribe, SubscribeState
from payment.utils import create_qrbill_for_subscription, to_pdf


def subscription_qr_bill_export_pdf(request: HttpRequest, usi: str):
    subscription = get_object_or_404(Subscribe, usi=usi)

    if (
        subscription.state not in SubscribeState.TO_PAY_STATES
        or subscription.open_amount().is_zero()
    ):
        raise Http404

    else:
        with TemporaryFile() as pdf_file:
            to_pdf(create_qrbill_for_subscription(subscription), pdf_file)
            length = pdf_file.tell()
            pdf_file.seek(0)
            response = HttpResponse(pdf_file, content_type="application/pdf")
            response["Content-Disposition"] = f"attachment; filename=QR-bill_{usi}.pdf"
            response["Content-Length"] = length
            return response

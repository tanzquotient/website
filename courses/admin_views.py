from urllib.parse import urlencode

import reversion
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import permission_required
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse

from courses.forms import VoucherGenerationForm
from courses.models import *


@staff_member_required
@permission_required("courses.add_voucher", raise_exception=True)
def voucher_generation_view(request: HttpRequest) -> HttpResponse:
    form = None

    if "generate" in request.POST:
        form = VoucherGenerationForm(request.POST)

        if form.is_valid():
            number_of_vouchers = form.cleaned_data["number_of_vouchers"]
            amount = form.cleaned_data.get("amount")
            purpose = form.cleaned_data["purpose"]
            expires_flag = form.cleaned_data["expires_flag"]
            expires = form.cleaned_data["expires"]
            comment = form.cleaned_data.get("voucher_comment") or ""
            recipients = list(form.cleaned_data.get("recipients") or [])

            for i in range(number_of_vouchers):
                with reversion.create_revision():
                    Voucher.objects.create(
                        purpose=purpose,
                        amount=amount,
                        expires=expires if expires_flag else None,
                        comment=comment,
                        sent_to=recipients[i] if recipients else None,
                    )
                    if request.user:
                        reversion.set_user(request.user)
                        reversion.set_comment(
                            f"{request.user.get_full_name()} created "
                            f"{number_of_vouchers} vouchers"
                        )

            base_url = reverse("admin:courses_voucher_changelist")
            query = {"issued_when": "today"}
            if comment:
                query["q"] = comment
            redirect_url = f"{base_url}?{urlencode(query)}"
            messages.info(
                request,
                ("Filtering for generated vouchers, based on issue date and comment."),
            )
            return HttpResponseRedirect(redirect_url)

    if not form:
        form = VoucherGenerationForm()

    return render(
        request, "courses/auth/action_voucher_generation.html", {"form": form}
    )

from courses.filters import *
from payment.admin_actions import *
from payment.filters import *
from payment.models import *


class SubscriptionPaymentInline(admin.TabularInline):
    model = SubscriptionPayment
    extra = 0

    raw_id_fields = ["subscription"]


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "state",
        "type",
        "credit_debit",
        "name",
        "date",
        "amount",
        "amount_to_reimburse",
        "currency_code",
        "remittance_user_string",
        "subscription_payments_amount_sum",
        "list_subscriptions",
    ]
    list_filter = ["state", "type", "credit_debit", "source"]
    search_fields = [
        "id",
        "name",
        "address",
        "transaction_id",
        "iban",
        "bic",
        "amount",
        "currency_code",
        "remittance_user_string",
        "filename",
    ]

    inlines = [SubscriptionPaymentInline]
    show_full_result_count = False
    actions = [
        process_payments,
        check_balance,
        mark_payment_as_irrelevant,
        mark_payment_as_course_payment,
        mark_archive,
    ]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related(
                "subscription_payments__subscription__user",
                "subscription_payments__subscription__course__offering",
            )
        )

    readonly_fields = (
        "credit_debit",
        "name",
        "date",
        "address",
        "transaction_id",
        "amount",
        "amount_to_reimburse",
        "currency_code",
        "remittance_user_string",
        "filename",
        "source",
        "file",
        "iban",
        "bic",
    )

    def has_add_permission(self, request):
        # payments come from the bank and Payrexx, the form lacks amount and date
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # "Check balance" skips Payrexx payments, so staff correct them by hand
        if obj and obj.is_payrexx:
            return [field for field in fields if field != "amount_to_reimburse"]
        return fields


@admin.register(FinanceFile)
class FinanceFileAdmin(admin.ModelAdmin):
    list_display = ["name", "processed", "created_at"]
    list_filter = ["processed"]
    search_fields = ["name"]
    readonly_fields = ["processed", "created_at"]

    def has_change_permission(self, request, obj=None):
        # the payments were imported from this file, so it has to stay as it was
        if obj and obj.processed:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj and obj.processed:
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        # would skip the check for processed files
        actions.pop("delete_selected", None)
        return actions


@admin.register(SubscriptionPayment)
class SubscriptionPaymentAdmin(admin.ModelAdmin):
    list_display = ["id", "payment", "subscription", "amount"]
    # change permission is only needed for raising the price
    readonly_fields = ["payment", "subscription", "amount"]
    list_filter = [SubscriptionPaymentFilter]
    search_fields = ["id", "amount"]
    actions = [raise_price_to_pay]
    show_full_result_count = False

    # payments are linked and unlinked on the payment itself
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                "payment",
                "subscription__user",
                "subscription__course__offering",
            )
        )


@admin.register(PayrexxGateway)
class PayrexxGatewayAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "subscription",
        "payment_method",
        "gross_amount",
        "status",
        "created_at",
        "gateway_id",
        "payrexx_transaction_id",
    ]
    list_filter = ["status", "payment_method"]
    search_fields = [
        "subscription__usi",
        "subscription__user__email",
        "subscription__user__first_name",
        "subscription__user__last_name",
        "gateway_id",
        "payrexx_transaction_id",
    ]
    raw_id_fields = ["subscription", "payment"]
    readonly_fields = [
        "gateway_id",
        "link",
        "gross_amount",
        "created_at",
        "payrexx_transaction_id",
        "payment",
    ]

    # written by the checkout and by Payrexx's notifications, kept as a record
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("subscription__user")

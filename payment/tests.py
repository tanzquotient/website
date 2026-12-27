import hashlib
import hmac
import importlib
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from courses.models import (
    Course,
    CourseType,
    Offering,
    PaymentMethod,
    Period,
    PriceReduction,
    Subscribe,
    SubscribeState,
    Teach,
    UserProfile,
    Voucher,
    VoucherPurpose,
)
from courses.services.subscriptions import confirm_subscription
from payment.models import Payment, PayrexxGateway, SubscriptionPayment
from payment.payment_processor import PaymentProcessor
from payment.services.payrexx import compute_gross
from payment.services.payrexx_settlement import (
    UnusableNotification,
    process_transaction,
)


# Vouchers render a PDF on creation, which should not end up in the media folder
@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class PaymentTestCase(TestCase):
    """Fixtures: a course costing 80 CHF for non-students."""

    def setUp(self):
        # force_login sends user_logged_in with a bare HttpRequest that has no
        # LANGUAGE_CODE, which UserProfile.set_language expects
        user_logged_in.disconnect(UserProfile.set_language)
        self.addCleanup(user_logged_in.connect, UserProfile.set_language)
        translation.activate("en")
        self.addCleanup(translation.deactivate)

        period = Period.objects.create(
            date_from=timezone.localdate(),
            date_to=timezone.localdate() + timedelta(days=30),
        )
        offering = Offering.objects.create(name="Test offering", period=period)
        course_type = CourseType.objects.create(couple_course=False)
        course_type.set_current_language("en")
        course_type.title = "Test type"
        course_type.save()
        self.course = Course.objects.create(
            name="Test course",
            type=course_type,
            offering=offering,
            price_without_legi=80,
        )

    def subscribe(self, name, state=SubscribeState.CONFIRMED, course=None) -> Subscribe:
        user = User.objects.create_user(
            username=name, first_name=name, email=f"{name}@example.com"
        )
        UserProfile.objects.get_or_create(user=user)
        subscription = Subscribe.objects.create(
            user=User.objects.get(pk=user.pk),
            course=course or self.course,
            state=state,
            personal_data_sharing=False,
        )
        return Subscribe.objects.get(pk=subscription.pk)

    def voucher(self, amount) -> Voucher:
        purpose = VoucherPurpose.objects.get_or_create(name="Test")[0]
        return Voucher.objects.create(amount=amount, purpose=purpose)

    def redeem(self, subscription, voucher):
        url = reverse("payment:subscription_payment", args=[subscription.usi])
        return self.client.post(url, {"voucher_code": voucher.key})

    def reload(self, subscription) -> Subscribe:
        return Subscribe.objects.get(pk=subscription.pk)


class VoucherTests(PaymentTestCase):
    def test_full_voucher_is_recorded_as_payment_method(self):
        subscription = self.subscribe("full")

        self.redeem(subscription, self.voucher(80))

        subscription = self.reload(subscription)
        self.assertEqual(subscription.state, SubscribeState.PAID)
        self.assertEqual(subscription.paymentmethod, "voucher")

    def test_stored_price_is_kept_and_remainder_issued(self):
        subscription = self.subscribe("adjusted")
        subscription.price_to_pay = 30
        subscription.save()
        voucher = self.voucher(40)

        self.redeem(subscription, voucher)

        self.assertEqual(self.reload(subscription).price_to_pay, 30)
        self.assertEqual(Voucher.objects.exclude(pk=voucher.pk).get().amount, 10)

    def test_voucher_is_kept_when_nothing_is_left_to_pay(self):
        subscription = self.subscribe("covered")
        subscription.price_to_pay = 0
        subscription.save()
        voucher = self.voucher(40)

        response = self.redeem(subscription, voucher)

        voucher.refresh_from_db()
        self.assertFalse(voucher.used)
        self.assertEqual(Voucher.objects.count(), 1)
        self.assertFalse(response.context["voucher_applied"])
        self.assertEqual(self.reload(subscription).state, SubscribeState.PAID)

    def test_only_confirmed_subscriptions_accept_vouchers(self):
        for state in (
            SubscribeState.NEW,
            SubscribeState.WAITING_LIST,
            SubscribeState.REJECTED,
        ):
            subscription = self.subscribe(state, state=state)
            voucher = self.voucher(10)

            self.redeem(subscription, voucher)
            voucher.apply_to(subscription, subscription.user)

            voucher.refresh_from_db()
            self.assertFalse(voucher.used, state)

    def test_qr_bill_is_only_offered_to_confirmed_subscriptions(self):
        for state, status in (
            (SubscribeState.NEW, 404),
            (SubscribeState.CONFIRMED, 200),
        ):
            subscription = self.subscribe(state, state=state)
            url = reverse(
                "payment:subscription_qr_bill_export_pdf", args=[subscription.usi]
            )

            self.assertEqual(self.client.get(url).status_code, status, state)


class PaidStateTests(PaymentTestCase):
    def test_paid_does_not_change_the_subscription(self):
        subscription = self.subscribe("waived")
        subscription.price_to_pay = 0
        subscription.save()

        self.assertTrue(subscription.paid())
        self.assertEqual(self.reload(subscription).state, SubscribeState.CONFIRMED)

    def test_price_of_zero_is_not_replaced_by_the_course_price(self):
        subscription = self.subscribe("free")
        subscription.price_to_pay = 0
        subscription.save()
        subscription.save()

        self.assertEqual(self.reload(subscription).price_to_pay, 0)

    def test_confirming_a_covered_subscription_marks_it_paid(self):
        subscription = self.subscribe("covered", state=SubscribeState.NEW)
        PriceReduction.objects.create(
            subscription=subscription, amount=80, used_voucher=self.voucher(80)
        )
        mail = "courses.services.subscriptions.send_participation_confirmation"

        with patch(mail, return_value=None):
            confirm_subscription(subscription)

        subscription = self.reload(subscription)
        self.assertEqual(subscription.state, SubscribeState.PAID)
        self.assertEqual(subscription.paymentmethod, "voucher")

    def test_confirming_keeps_a_stored_price(self):
        subscription = self.subscribe("discounted", state=SubscribeState.NEW)
        subscription.price_to_pay = 30
        subscription.save()
        mail = "courses.services.subscriptions.send_participation_confirmation"

        with patch(mail, return_value=None):
            confirm_subscription(subscription)

        self.assertEqual(self.reload(subscription).price_to_pay, 30)

    def test_repair_command_only_touches_covered_subscriptions(self):
        covered = self.subscribe("covered")
        covered.price_to_pay = 0
        covered.save()
        unpaid = self.subscribe("unpaid")

        with patch("builtins.print"):
            call_command("fix_payment_states")

        self.assertEqual(self.reload(covered).state, SubscribeState.PAID)
        self.assertEqual(self.reload(unpaid).state, SubscribeState.CONFIRMED)


class BankTransferTests(PaymentTestCase):
    def transfer(self, amount, *subscriptions, remittance=None) -> Payment:
        payment = Payment.objects.create(
            date=timezone.now(),
            transaction_id=str(Payment.objects.count()),
            amount=amount,
            currency_code="CHF",
            remittance_user_string=remittance
            or " ".join(f"USI-{s.usi}" for s in subscriptions),
            credit_debit="credit",
        )
        PaymentProcessor.process_payments()
        payment.refresh_from_db()
        return payment

    def overpayments(self, subscription) -> list:
        links = SubscriptionPayment.objects.filter(subscription=subscription)
        return sorted(link.overpayment for link in links)

    def test_only_the_open_amount_is_credited(self):
        subscription = self.subscribe("twice")

        self.transfer(30, subscription)
        second = self.transfer(80, subscription)

        self.assertEqual(self.reload(subscription).sum_of_payments(), 80)
        self.assertEqual(second.amount_to_reimburse, 30)
        self.assertEqual(self.overpayments(subscription), [0, 30])

    def test_later_transfers_are_linked_without_being_credited(self):
        subscription = self.subscribe("later")

        self.transfer(80, subscription)
        later = self.transfer(80, subscription)

        self.assertEqual(later.state, "manual")
        self.assertEqual(self.reload(subscription).sum_of_payments(), 80)
        self.assertEqual(self.overpayments(subscription), [0, 80])

    def test_money_for_an_unlinked_subscription_is_not_an_overpayment(self):
        confirmed = self.subscribe("confirmed")
        unconfirmed = self.subscribe("new", state=SubscribeState.NEW)

        self.transfer(160, confirmed, unconfirmed)

        self.assertEqual(self.overpayments(confirmed), [0])

    def test_excess_over_two_subscriptions_is_listed_once(self):
        first, second = self.subscribe("first"), self.subscribe("second")

        self.transfer(200, first, second)

        self.assertEqual(self.overpayments(first) + self.overpayments(second), [0, 40])

    def test_reimbursement_booked_by_hand_is_not_an_overpayment(self):
        subscription = self.subscribe("reimbursed")
        reimbursement = Payment.objects.create(
            date=timezone.now(),
            transaction_id="reimbursement",
            amount=80,
            currency_code="CHF",
            credit_debit="debit",
        )
        SubscriptionPayment.objects.create(
            payment=reimbursement, subscription=subscription, amount=-80
        )

        PaymentProcessor.check_balance(Payment.objects.filter(pk=reimbursement.pk))

        self.assertEqual(self.overpayments(subscription), [0])

    def test_reimbursement_is_shown_as_a_refund(self):
        subscription = self.subscribe("refunded")
        reimbursement = Payment.objects.create(
            date=timezone.now(),
            transaction_id="refund",
            amount=30,
            currency_code="CHF",
            credit_debit="debit",
        )
        SubscriptionPayment.objects.create(
            payment=reimbursement, subscription=subscription, amount=-30
        )
        url = reverse("payment:subscription_payment", args=[subscription.usi])

        response = self.client.get(url)

        self.assertContains(response, "Refund")
        self.assertNotContains(response, "-&nbsp;-30")

    def test_stale_overpayment_is_reset_when_over_allocated(self):
        subscription = self.subscribe("edited")
        payment = self.transfer(100, subscription)
        payment.subscription_payments.update(amount=120)

        PaymentProcessor.check_balance(Payment.objects.filter(pk=payment.pk))

        payment.refresh_from_db()
        self.assertEqual(payment.amount_to_reimburse, 0)


class PayrexxTests(PaymentTestCase):
    def test_twint_fee_is_taken_from_the_checkout_not_the_reported_brand(self):
        subscription = self.subscribe("twint")
        gross = compute_gross(subscription, "twint")
        PayrexxGateway.objects.create(
            subscription=subscription,
            payment_method=PayrexxGateway.METHOD_TWINT,
            gateway_id=1,
            link="https://example.com/pay",
            gross_amount=gross,
        )
        transaction = {
            "id": 7,
            "status": "confirmed",
            "amount": int(gross * 100),
            "invoice": {"referenceId": subscription.usi, "paymentRequestId": 1},
            "payment": {"brand": "an unexpected brand name"},
        }

        with patch("courses.emailcenter.send_online_payment_successful"):
            process_transaction(transaction)

        subscription = self.reload(subscription)
        self.assertEqual(subscription.sum_of_payments(), 80)
        self.assertEqual(subscription.state, SubscribeState.PAID)
        self.assertEqual(subscription.paymentmethod, "twint")

    def test_twint_charge_is_rounded_up_to_5_centimes(self):
        subscription = self.subscribe("rounded")
        gross = compute_gross(subscription, "twint")
        self.assertEqual(gross % Decimal("0.05"), 0)
        transaction = {
            "id": 8,
            "status": "confirmed",
            "amount": int(gross * 100),
            "invoice": {"referenceId": subscription.usi},
            "payment": {"brand": "twint"},
        }

        with patch("courses.emailcenter.send_online_payment_successful"):
            process_transaction(transaction)

        payment = Payment.objects.get(transaction_id="8")
        self.assertEqual(payment.amount_to_reimburse, 0)
        self.assertEqual(self.reload(subscription).sum_of_payments(), 80)


class PayrexxTestCase(PaymentTestCase):
    """A card payment of 81.53 CHF covers the course price of 80 CHF."""

    def setUp(self):
        super().setUp()
        mail = patch("courses.emailcenter.send_online_payment_successful")
        mail.start()
        self.addCleanup(mail.stop)

    def notification(self, subscription, transaction_id=1, **changes) -> dict:
        return {
            "id": transaction_id,
            "status": "confirmed",
            "amount": 8153,
            "invoice": {"referenceId": subscription.usi},
            "payment": {"brand": "visa"},
            **changes,
        }

    def refund(self, subscription, transaction_id, cents, **changes) -> dict:
        return self.notification(
            subscription,
            transaction_id,
            status="partially-refunded",
            amount=-cents,
            originalTransactionId=1,
            **changes,
        )

    def post(self, body, key="test-key", signature=None, allow_test=False):
        body = json.dumps(body).encode()
        if signature is None:
            signature = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
        config = {
            **settings.PAYREXX,
            "webhook_signing_key": "test-key",
            "allow_test_payments": allow_test,
        }
        with self.settings(PAYREXX=config):
            return self.client.post(
                reverse("payrexx_webhook"),
                body,
                content_type="application/json",
                headers={"X-Webhook-Signature": signature},
            )

    def payment(self, transaction_id=1) -> Payment:
        return Payment.objects.get(transaction_id=str(transaction_id))


class PayrexxWebhookTests(PayrexxTestCase):
    def test_wrong_or_malformed_requests_are_rejected(self):
        body = {"transaction": self.notification(self.subscribe("signed"))}

        self.assertEqual(self.post(body, key="wrong-key").status_code, 400)
        self.assertEqual(self.post(body, signature="ä").status_code, 400)
        self.assertEqual(self.post([body]).status_code, 400)
        self.assertEqual(self.post({"transaction": "x"}).status_code, 200)
        self.assertEqual(Payment.objects.count(), 0)

    def test_test_payments_are_only_booked_when_allowed(self):
        subscription = self.subscribe("test")
        body = {"transaction": self.notification(subscription, mode="TEST")}

        self.post(body)
        self.assertEqual(Payment.objects.count(), 0)

        self.post(body, allow_test=True)
        self.assertEqual(Payment.objects.count(), 1)

    def test_unusable_notifications_are_requested_again(self):
        subscription = self.subscribe("early")
        for transaction in (
            self.refund(subscription, 2, 1000),
            self.notification(subscription, status="chargeback"),
            self.notification(subscription, amount=None),
        ):
            response = self.post({"transaction": transaction})

            self.assertEqual(response.status_code, 409, transaction)
        self.assertEqual(Payment.objects.count(), 0)

        # The corrected delivery is not mistaken for a repetition
        self.post({"transaction": self.notification(subscription)})
        self.assertEqual(self.reload(subscription).state, SubscribeState.PAID)


class PayrexxSettlementTests(PayrexxTestCase):
    def test_repeated_delivery_is_booked_once(self):
        subscription = self.subscribe("repeated")

        process_transaction(self.notification(subscription))
        process_transaction(self.notification(subscription))

        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.reload(subscription).sum_of_payments(), 80)

    def test_unneeded_payment_is_returned_with_the_fee(self):
        paid = self.subscribe("paid", state=SubscribeState.PAID)
        covered = self.subscribe("covered")
        covered.price_to_pay = 0
        covered.save()

        process_transaction(self.notification(paid, 1))
        process_transaction(self.notification(covered, 2))

        for transaction_id in (1, 2):
            payment = self.payment(transaction_id)
            self.assertEqual(str(payment.amount_to_reimburse), "81.53")
            self.assertEqual(payment.state, "manual")

    def test_refund_lowers_the_amount_paid_and_reopens(self):
        subscription = self.subscribe("refunded")
        process_transaction(self.notification(subscription))

        process_transaction(self.refund(subscription, 2, 3000))
        process_transaction(self.refund(subscription, 2, 3000))

        subscription = self.reload(subscription)
        self.assertEqual(subscription.sum_of_payments(), 50)
        self.assertEqual(subscription.state, SubscribeState.CONFIRMED)

    def test_refund_keeps_a_partly_cash_paid_subscription(self):
        subscription = self.subscribe("cash")
        process_transaction(self.notification(subscription, amount=5000))
        subscription.mark_as_paid(PaymentMethod.COURSE)

        process_transaction(self.refund(subscription, 2, 3000))

        self.assertEqual(self.reload(subscription).state, SubscribeState.PAID)
        self.assertEqual(self.payment().state, "manual")

    def test_each_new_problem_puts_the_payment_back_in_the_queue(self):
        subscription = self.subscribe("disputed")
        process_transaction(self.notification(subscription))
        unexpected = self.notification(subscription, status="refunded", amount=1000)
        process_transaction(unexpected)
        Payment.objects.update(state="processed")

        process_transaction(unexpected)
        self.assertEqual(self.payment().state, "processed")

        process_transaction({**unexpected, "amount": 2000})
        self.assertEqual(self.payment().state, "manual")

    def test_chargeback_without_reference_is_found_by_subscription(self):
        subscription = self.subscribe("chargeback")
        process_transaction(self.notification(subscription))

        process_transaction(
            self.notification(subscription, 9, status="chargeback", amount=-8153)
        )

        self.assertEqual(self.payment().state, "manual")

    def test_unknown_dispute_without_subscription_is_unusable(self):
        transaction = {"id": 9, "status": "disputed"}

        with self.assertRaises(UnusableNotification):
            process_transaction(transaction)

    def test_balance_check_does_not_turn_the_fee_into_a_reimbursement(self):
        subscription = self.subscribe("balance")
        process_transaction(self.notification(subscription))
        process_transaction(
            self.notification(subscription, status="disputed"),
        )

        PaymentProcessor.check_balance(Payment.objects.all())

        self.assertEqual(self.payment().amount_to_reimburse, 0)

    def test_staff_can_correct_the_reimbursement_of_a_payrexx_payment(self):
        process_transaction(self.notification(self.subscribe("payrexx")))
        bank = Payment(remittance_user_string="payrexx-typed by the payer")
        model_admin = admin.site._registry[Payment]

        editable = model_admin.get_readonly_fields(None, self.payment())
        read_only = model_admin.get_readonly_fields(None, bank)

        self.assertNotIn("amount_to_reimburse", editable)
        self.assertIn("amount_to_reimburse", read_only)


class PayrexxCheckoutTests(PaymentTestCase):
    def setUp(self):
        super().setUp()
        self.course.payrexx_enabled = True
        self.course.save()

    def checkout(self, subscription):
        url = reverse("payment:payrexx_gateway", args=[subscription.usi, "card"])
        # The package exports the view under the name of its module
        view = importlib.import_module("payment.views.payrexx_gateway_view")
        created = ("https://example.com/pay", 1, 81.53)
        with patch.object(view, "create_gateway", return_value=created) as create:
            return self.client.post(url), create

    def open_payment_page(self, subscription):
        url = reverse("payment:subscription_payment", args=[subscription.usi])
        return self.client.get(url, {"payrexx_success": 1})

    def test_checkout_returns_to_the_payment_page_marked_as_successful(self):
        response, create = self.checkout(self.subscribe("returning"))

        self.assertEqual(response["Location"], "https://example.com/pay")
        self.assertIn("?payrexx_success=1", create.call_args.kwargs["success_url"])
        self.assertNotIn("payrexx_success", create.call_args.kwargs["cancel_url"])

    def test_outdated_checkout_button_leads_back_to_the_payment_page(self):
        covered = self.subscribe("covered")
        covered.price_to_pay = 0
        covered.save()
        for subscription in (self.subscribe("new", state=SubscribeState.NEW), covered):
            response, create = self.checkout(subscription)

            self.assertIn(subscription.usi, response["Location"])
            create.assert_not_called()

    def test_no_second_payment_is_offered_while_one_is_processing(self):
        subscription = self.subscribe("waiting")
        self.checkout(subscription)

        response = self.open_payment_page(subscription)

        self.assertContains(response, "Your payment is being processed")
        self.assertNotContains(response, "paymentOptionsAccordion")

    def test_processing_ends_once_the_checkout_is_booked(self):
        subscription = self.subscribe("underpaid")
        self.checkout(subscription)
        PayrexxGateway.objects.update(status=PayrexxGateway.COMPLETED)

        response = self.open_payment_page(subscription)

        self.assertNotContains(response, "Your payment is being processed")
        self.assertContains(response, "paymentOptionsAccordion")


class MarkAsPaidTests(PaymentTestCase):
    def test_outdated_object_does_not_overwrite_the_payment_method(self):
        subscription = self.subscribe("stale")
        outdated = self.reload(subscription)
        with patch("courses.emailcenter.send_online_payment_successful"):
            subscription.mark_as_paid(PaymentMethod.CARD)

        self.assertFalse(outdated.mark_as_paid(PaymentMethod.COURSE))
        self.assertEqual(self.reload(subscription).paymentmethod, "card")


class TeacherConfirmationTests(PaymentTestCase):
    def test_teacher_cannot_mark_another_course_as_paid(self):
        other = Course.objects.create(
            name="Other course", type=self.course.type, offering=self.course.offering
        )
        subscription = self.subscribe("student", course=other)
        teacher = User.objects.create_user(
            username="teacher", email="teacher@example.com"
        )
        Teach.objects.create(teacher=teacher, course=self.course)
        self.client.force_login(teacher)

        response = self.client.post(
            reverse(
                "payment:coursepayment_paid",
                args=[self.course.id, subscription.usi],
            )
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.reload(subscription).state, SubscribeState.CONFIRMED)

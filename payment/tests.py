from datetime import timedelta
from unittest.mock import patch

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
from payment.services.payrexx_settlement import process_transaction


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

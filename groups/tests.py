from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from cms import api
from cms.admin.permissionadmin import PERMISSION_ADMIN_INLINES
from cms.models import GlobalPagePermission, PageUser, PageUserGroup
from cms.utils.permissions import current_user
from django.contrib import admin
from django.contrib.auth.models import Group, Permission, User
from django.contrib.auth.signals import user_logged_in
from django.contrib.sites.models import Site
from django.core.exceptions import ValidationError
from django.db.models import ProtectedError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from django_celery_beat.models import IntervalSchedule, PeriodicTask
from survey.models import Answer, Choice, QuestionGroup, Survey, SurveyInstance
from survey.models import Question as SurveyQuestion
from url_shortener.models import ShortLink
from django_celery_results.models import GroupResult, TaskResult
from reversion import revisions as reversion
from reversion.models import Version

from courses.admin_actions import enable_early_signup
from courses.utils.duplicate_users.merge_duplicate_users import merge_duplicate_users
from courses.models import (
    LessonOccurrenceTeach,
    LessonOccurrence,
    Attendance,
    Address,
    BankAccount,
    Confirmation,
    Course,
    CourseSubscriptionType,
    CourseType,
    LessonDetails,
    Offering,
    OfferingType,
    Period,
    Rejection,
    Room,
    RoomAccessCode,
    RoomAccessCodeView,
    RoomCancellation,
    Skill,
    SkillDanceLevel,
    Style,
    Subscribe,
    Teach,
    TeacherWelcome,
    UserProfile,
    Voucher,
    VoucherPurpose,
)
from email_system.models import GeneratedIndividualEmail, GroupEmail
from email_system.services import copy_group_email
from events.models import Event, EventCategory
from faq.models import Question
from groups.admin.tq_user_admin import EmailAddressInline, SubscribeInlineForUser
from groups.definitions import GroupDefinitions


def create_staff(username, *permissions, **kwargs):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.invalid",
        is_staff=True,
        **kwargs,
    )
    for permission in permissions:
        app_label, codename = permission.split(".")
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=codename)
        )
    return user


from partners.models import Partner
from post_office.models import Attachment, Email, Log
from payment.models import (
    FinanceFile,
    Payment,
    PaymentReminder,
    PayrexxGateway,
    SubscriptionPayment,
)


class AdminTestCase(TestCase):
    def setUp(self):
        # force_login sends user_logged_in with a bare HttpRequest that has no
        # LANGUAGE_CODE, which UserProfile.set_language expects
        user_logged_in.disconnect(UserProfile.set_language)
        self.addCleanup(user_logged_in.connect, UserProfile.set_language)
        self.superuser = create_staff("superuser", is_superuser=True)
        self.other = create_staff("other")

    def request_for(self, user):
        request = RequestFactory().get("/")
        request.user = User.objects.get(pk=user.pk)
        return request


class UserAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.editor = create_staff("editor", "auth.view_user", "auth.change_user")
        self.user_admin = admin.site.get_model_admin(User)

    def test_nobody_creates_or_deletes_users(self):
        request = self.request_for(self.superuser)

        self.assertFalse(self.user_admin.has_add_permission(request))
        self.assertFalse(self.user_admin.has_delete_permission(request, self.other))

    def test_no_per_user_permissions(self):
        request = self.request_for(self.superuser)

        form_class = self.user_admin.get_form(request, self.other)

        self.assertNotIn("user_permissions", form_class.base_fields)

    def test_superusers_are_off_limits(self):
        self.client.force_login(self.editor)

        for name in ["admin:auth_user_change", "admin:auth_user_password_change"]:
            url = reverse(name, args=[self.superuser.pk])
            self.assertEqual(self.client.post(url).status_code, 403, name)

    def test_bulk_deactivation_skips_superusers(self):
        self.client.force_login(self.editor)

        self.client.post(
            reverse("admin:auth_user_changelist"),
            {
                "action": "make_inactive",
                "_selected_action": [self.superuser.pk, self.other.pk],
            },
        )

        self.superuser.refresh_from_db()
        self.other.refresh_from_db()
        self.assertTrue(self.superuser.is_active)
        self.assertFalse(self.other.is_active)

    def test_grant_student_status_needs_its_own_permission(self):
        granter = create_staff(
            "granter", "auth.view_user", "courses.add_studentvaliditygrant"
        )

        self.assertIn(
            "grant_student_validity",
            self.user_admin.get_actions(self.request_for(granter)),
        )
        self.assertNotIn(
            "grant_student_validity",
            self.user_admin.get_actions(self.request_for(self.editor)),
        )

    def test_automatic_groups_cannot_be_changed_on_the_user(self):
        joined, _ = Group.objects.get_or_create(name=GroupDefinitions.NEWSLETTER.name)
        not_joined, _ = Group.objects.get_or_create(
            name=GroupDefinitions.ALL_TEACHERS.name
        )
        manual = Group.objects.create(name="Manual group")
        self.other.groups.set([joined])
        request = self.request_for(self.superuser)
        form_class = self.user_admin.get_form(request, self.other)

        def form_with(group):
            return form_class(
                {
                    "username": self.other.username,
                    "date_joined_0": "2026-01-01",
                    "date_joined_1": "12:00:00",
                    "groups": [group.pk],
                },
                instance=self.other,
            )

        self.assertFalse(form_with(not_joined).is_valid())

        form = form_with(manual)
        self.assertTrue(form.is_valid(), form.errors)
        form.save(commit=False).save()
        self.user_admin.save_related(request, form, [], change=True)

        self.assertEqual(set(self.other.groups.all()), {joined, manual})

    def test_unused_admins_are_removed(self):
        for model in [EmailAddress, PageUser, PageUserGroup, TaskResult, GroupResult]:
            self.assertFalse(admin.site.is_registered(model), model)


class EmailAddressInlineTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.first = EmailAddress.objects.create(
            user=self.other, email="first@example.invalid", primary=True
        )
        self.second = EmailAddress.objects.create(
            user=self.other, email="second@example.invalid"
        )

    def formset(self, primaries):
        inline = EmailAddressInline(User, admin.site)
        formset_class = inline.get_formset(self.request_for(self.superuser), self.other)
        prefix = formset_class.get_default_prefix()
        data = {f"{prefix}-TOTAL_FORMS": 2, f"{prefix}-INITIAL_FORMS": 2}
        for index, address in enumerate([self.first, self.second]):
            row = f"{prefix}-{index}"
            data[f"{row}-id"] = address.pk
            data[f"{row}-user"] = self.other.pk
            data[f"{row}-email"] = address.email
            if address in primaries:
                data[f"{row}-primary"] = "on"
        return formset_class(
            data,
            instance=self.other,
            queryset=EmailAddress.objects.order_by("pk"),
        )

    def test_primary_can_move_to_another_address(self):
        formset = self.formset(primaries=[self.second])

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertFalse(self.first.primary)
        self.assertTrue(self.second.primary)

    def test_moving_the_primary_updates_the_account(self):
        formset = self.formset(primaries=[self.second])

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.other.refresh_from_db()
        self.assertEqual(self.other.email, self.second.email)

    def test_the_old_primary_can_be_deleted_in_the_same_save(self):
        formset = self.formset(primaries=[self.first, self.second])
        formset.data[f"{formset.prefix}-0-DELETE"] = "on"

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.other.refresh_from_db()
        self.assertEqual(self.other.email, self.second.email)

    def test_an_account_keeps_a_primary_address(self):
        self.assertFalse(self.formset(primaries=[]).is_valid())

    def test_only_one_primary(self):
        self.assertFalse(self.formset(primaries=[self.first, self.second]).is_valid())


class GroupAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.manager = create_staff("manager", "groups.change_group_members")
        self.viewer = create_staff("viewer", "auth.view_group")
        self.permission, self.other_permission = Permission.objects.order_by("pk")[:2]
        self.group = Group.objects.create(name="Manual group")
        self.group.permissions.add(self.permission)

    def post(self, user, group, **data):
        self.client.force_login(user)
        url = reverse("admin:auth_group_change", args=[group.pk])
        return self.client.post(url, data)

    def test_member_manager_changes_members_only(self):
        response = self.post(
            self.manager,
            self.group,
            name="Renamed",
            permissions=[self.other_permission.pk],
            users=[self.other.pk],
        )

        self.assertEqual(response.status_code, 302)
        self.group.refresh_from_db()
        self.assertEqual(self.group.name, "Manual group")
        self.assertEqual(list(self.group.permissions.all()), [self.permission])
        self.assertEqual(list(self.group.user_set.all()), [self.other])

    def test_member_manager_sees_only_the_groups_permissions(self):
        self.client.force_login(self.manager)

        response = self.client.get(
            reverse("admin:auth_group_change", args=[self.group.pk])
        )

        self.assertContains(response, str(self.permission))
        self.assertNotContains(response, str(self.other_permission))

    def test_view_permission_changes_nothing(self):
        response = self.post(self.viewer, self.group, users=[self.other.pk])

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.group.user_set.exists())

    def test_automatic_group_members_stay_untouched(self):
        group, _ = Group.objects.get_or_create(name=GroupDefinitions.NEWSLETTER.name)
        group.user_set.set([self.other])

        self.post(self.superuser, group, name=group.name)

        self.assertEqual(list(group.user_set.all()), [self.other])


class AddressAdminTests(AdminTestCase):
    def test_hidden_from_the_menu_but_still_editable(self):
        request = self.request_for(self.superuser)
        model_admin = admin.site.get_model_admin(Address)

        self.assertEqual(model_admin.get_model_perms(request), {})
        self.assertTrue(model_admin.has_change_permission(request))


class BankAccountAdminTests(AdminTestCase):
    def test_there_is_no_bank_account_page(self):
        self.assertFalse(admin.site.is_registered(BankAccount))

    def test_finance_fields_on_the_user_page_need_permission(self):
        account = BankAccount.objects.create(iban="CH9300762011623852957")
        UserProfile.objects.update_or_create(
            user=self.other,
            defaults={"bank_account": account, "ahv_number": "756.0000.0000.01"},
        )
        url = reverse("admin:auth_user_change", args=[self.other.pk])
        viewer = User.objects.create(username="viewer", is_staff=True)
        viewer.user_permissions.set(
            Permission.objects.filter(codename__in=["view_user", "view_userprofile"])
        )

        self.client.force_login(viewer)
        response = self.client.get(url)
        self.assertNotContains(response, account.iban)
        self.assertNotContains(response, "756.0000.0000.01")
        self.assertNotContains(response, "fixed_hourly_wage")

        viewer.user_permissions.add(
            Permission.objects.get(codename="view_finance_data")
        )
        response = self.client.get(url)
        self.assertContains(response, account.iban)
        self.assertContains(response, "756.0000.0000.01")


class MailLogAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        course_type = CourseType.objects.create()
        course = Course.objects.create(
            name="Course",
            offering=Offering.objects.create(
                name="Offering",
                period=Period.objects.create(
                    date_from="2026-01-01", date_to="2026-02-01"
                ),
            ),
            type=course_type,
            subscription_type=CourseSubscriptionType.REGULAR,
        )
        self.subscription = Subscribe.objects.create(user=self.other, course=course)
        Confirmation.objects.create(subscription=self.subscription)
        Rejection.objects.create(subscription=self.subscription)
        PaymentReminder.objects.create(subscription=self.subscription)
        payment = Payment.objects.create(date=timezone.now(), amount=10)
        SubscriptionPayment.objects.create(
            payment=payment, subscription=self.subscription, amount=10
        )

    def test_only_shown_on_the_subscription(self):
        self.assertFalse(admin.site.is_registered(Confirmation))
        self.assertFalse(admin.site.is_registered(Rejection))
        self.assertFalse(admin.site.is_registered(PaymentReminder))

        url = reverse("admin:courses_subscribe_change", args=[self.subscription.pk])
        self.client.force_login(self.superuser)
        response = self.client.get(url)

        self.assertContains(response, "confirmations-TOTAL_FORMS")
        self.assertContains(response, "rejections-TOTAL_FORMS")
        self.assertContains(response, "payment_reminders-TOTAL_FORMS")
        self.assertContains(response, "subscription_payments-TOTAL_FORMS")
        inlines = response.context["inline_admin_formsets"]
        self.assertFalse(any(i.has_add_permission for i in inlines))
        self.assertFalse(any(i.has_change_permission for i in inlines))
        self.assertFalse(any(i.formset.can_delete for i in inlines))

    def test_person_and_consent_cannot_be_changed_and_no_bulk_delete(self):
        model_admin = admin.site.get_model_admin(Subscribe)
        request = self.request_for(self.superuser)
        other_course = Course.objects.create(
            name="Other",
            offering=self.subscription.course.offering,
            type=self.subscription.course.type,
            subscription_type=CourseSubscriptionType.REGULAR,
        )
        Subscribe.objects.create(user=self.other, course=other_course)

        form_class = model_admin.get_form(request, self.subscription)

        for name in ("user", "personal_data_sharing"):
            self.assertTrue(form_class.base_fields[name].disabled, name)
        self.assertFalse(model_admin.get_form(request).base_fields["user"].disabled)
        self.assertNotIn("delete_selected", model_admin.get_actions(request))

        # moving into a course the person is already in is a form error
        form = form_class({"course": other_course.pk}, instance=self.subscription)
        self.assertFalse(form.is_valid())
        self.assertTrue(form.non_field_errors(), form.errors)


class LessonDetailsAdminTests(AdminTestCase):
    def test_there_is_no_lesson_details_page(self):
        # deleting one there would delete the lesson it belongs to
        self.assertFalse(admin.site.is_registered(LessonDetails))


class CourseAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        course_type = CourseType()
        course_type.set_current_language("en")
        course_type.title = "Type"
        course_type.save()
        self.course = Course.objects.create(
            name="Course",
            offering=Offering.objects.create(
                name="Offering",
                period=Period.objects.create(
                    date_from="2026-01-01", date_to="2026-02-01"
                ),
            ),
            type=course_type,
            subscription_type=CourseSubscriptionType.REGULAR,
        )

    def actions_for(self, model, *codenames):
        name = "-".join(codenames)
        user = User.objects.create(
            username=name, email=f"{name}@example.invalid", is_staff=True
        )
        user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
        return set(
            admin.site.get_model_admin(model).get_actions(self.request_for(user))
        )

    def test_viewers_only_get_actions_that_change_nothing(self):
        exports = {
            "export_confirmed_subscriptions",
        }

        self.assertEqual(self.actions_for(Course, "view_course"), exports)
        self.assertEqual(self.actions_for(Subscribe, "view_subscribe"), {"emaillist"})
        self.assertIn("cancel", self.actions_for(Course, "change_course"))

    def test_cancelling_asks_for_confirmation(self):
        self.client.force_login(self.superuser)
        url = reverse("admin:courses_course_changelist")
        data = {"action": "cancel", "_selected_action": [self.course.pk]}

        response = self.client.post(url, data)

        self.assertContains(response, "Cancel these courses")
        self.course.refresh_from_db()
        self.assertFalse(self.course.cancelled)

        self.client.post(url, {**data, "confirm": "1"})

        self.course.refresh_from_db()
        self.assertTrue(self.course.cancelled)

    def test_exporting_subscriptions_asks_for_the_format(self):
        self.client.force_login(self.superuser)
        url = reverse("admin:courses_course_changelist")
        data = {
            "action": "export_confirmed_subscriptions",
            "_selected_action": [self.course.pk],
        }

        self.assertContains(self.client.post(url, data), 'name="format"')

        for fmt in ("csv", "xlsx", "csv_google", "vcard"):
            response = self.client.post(url, {**data, "export": "1", "format": fmt})

            self.assertIn("attachment", response["Content-Disposition"], fmt)
            if fmt == "csv_google":
                # only the header Google expects, not the normal one as well
                self.assertEqual(len(response.content.decode().splitlines()), 1)

    def test_no_add_change_delete_buttons_next_to_related_records(self):
        model_admin = admin.site.get_model_admin(Course)
        form = model_admin.get_form(self.request_for(self.superuser))

        for name in ("type", "partner", "offering", "room"):
            widget = form.base_fields[name].widget
            self.assertFalse(widget.can_add_related, name)
            self.assertFalse(widget.can_change_related, name)
            self.assertFalse(widget.can_delete_related, name)

    def test_periods_can_be_added_and_deleted_but_not_edited_in_place(self):
        request = self.request_for(self.superuser)

        for model in (Course, Offering):
            form = admin.site.get_model_admin(model).get_form(request)
            widget = form.base_fields["period"].widget
            self.assertTrue(widget.can_add_related, model)
            self.assertTrue(widget.can_delete_related, model)
            self.assertFalse(widget.can_change_related, model)

    def test_offering_actions_that_give_out_data(self):
        payments = {
            "export_teacher_payment_information_csv",
            "export_teacher_payment_information_excel",
        }

        self.assertEqual(self.actions_for(Offering, "view_offering"), set())
        self.assertEqual(
            self.actions_for(Offering, "view_offering", "view_subscribe"),
            {"offering_emaillist"},
        )
        self.assertEqual(
            self.actions_for(Offering, "view_offering", "view_finance_data"),
            payments,
        )

    def test_finance_pages_need_more_than_admin_access(self):
        offering = self.course.offering.pk
        urls = [
            reverse(f"payment:{name}", args=[offering])
            for name in (
                "offering_teachers_export",
                "offering_teachers",
                "offering_revenue",
                "offering_courses",
                "offering_unpaid",
            )
        ]
        staff = create_staff("plain-staff")
        self.client.force_login(staff)

        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403, url)

        staff.user_permissions.add(Permission.objects.get(codename="view_finance_data"))
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)

        # reading is not enough to send reminders or mark as paid
        unpaid = reverse("payment:offering_unpaid", args=[offering])
        response = self.client.post(unpaid, {"remind": "all"})
        self.assertEqual(response.status_code, 403)

        # nor to complete courses, which needs the right to change them
        teachers = reverse("payment:offering_teachers", args=[offering])
        body = {"course": "all", "fill_empty_lessons": False}
        post = lambda: (
            self.client.post(
                teachers, body, content_type="application/json"
            ).status_code
        )
        self.assertNotContains(self.client.get(teachers), "data-course-id=")
        self.assertEqual(post(), 403)
        staff.user_permissions.set(
            Permission.objects.filter(codename="change_lessonoccurrence")
        )
        self.assertEqual(post(), 200)
        self.assertEqual(self.client.get(teachers).status_code, 403)


class PeriodAdminTests(AdminTestCase):
    def test_only_periods_that_are_not_over_can_change_their_dates(self):
        model_admin = admin.site.get_model_admin(Period)
        request = self.request_for(self.superuser)
        today = timezone.localdate()

        for date_to, locked in ((today - timedelta(days=1), True), (today, False)):
            period = Period.objects.create(date_from="2020-01-01", date_to=date_to)
            readonly = model_admin.get_readonly_fields(request, period)
            inline = model_admin.get_inline_instances(request, period)

            self.assertEqual("date_from" in readonly, locked)
            self.assertEqual("date_to" in readonly, locked)
            for check in ("add", "change", "delete"):
                allowed = any(
                    getattr(i, f"has_{check}_permission")(request, period)
                    for i in inline
                )
                self.assertEqual(allowed, not locked, check)


class RoomAccessCodeLogTests(AdminTestCase):
    def test_a_revealed_code_cannot_be_deleted(self):
        code = RoomAccessCode.objects.create(
            room=Room.objects.create(name="Room"),
            valid_from="2026-01-01",
            valid_until="2026-12-31",
            code="1234",
            display_format=RoomAccessCode.DisplayFormat.PLAIN,
            visibility=RoomAccessCode.Visibility.STAFF,
        )
        RoomAccessCodeView.objects.create(user=self.other, access_code=code)

        with self.assertRaises(ProtectedError):
            code.delete()


class RoomCancellationAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.room = Room.objects.create(name="Room")
        self.past = RoomCancellation.objects.create(
            room=self.room, date=self.today - timedelta(days=1)
        )
        self.upcoming = RoomCancellation.objects.create(
            room=self.room, date=self.today + timedelta(days=1)
        )
        self.model_admin = admin.site.get_model_admin(RoomCancellation)
        self.request = self.request_for(self.superuser)

    def test_past_cancellations_are_read_only(self):
        for check in ("change", "delete"):
            allowed = getattr(self.model_admin, f"has_{check}_permission")
            self.assertFalse(allowed(self.request, self.past), check)
            self.assertTrue(allowed(self.request, self.upcoming), check)

        self.assertNotIn("delete_selected", self.model_admin.get_actions(self.request))

    def test_past_cancellations_are_locked_on_the_room_page(self):
        room_admin = admin.site.get_model_admin(Room)
        inline = next(
            i
            for i in room_admin.get_inline_instances(self.request, self.room)
            if i.model is RoomCancellation
        )
        formset = inline.get_formset(self.request, self.room)(instance=self.room)

        locked = {
            form.instance.pk: form.fields["DELETE"].disabled
            for form in formset.initial_forms
        }

        self.assertEqual(locked, {self.past.pk: True, self.upcoming.pk: False})

        # saving the page ignores what was submitted for a past row
        data = {
            formset.add_prefix(name): value
            for name, value in formset.management_form.initial.items()
        }
        for form in formset.initial_forms:
            data[form.add_prefix("id")] = form.instance.pk
            data[form.add_prefix("room")] = self.room.pk
            data[form.add_prefix("date")] = self.today + timedelta(days=5)
            data[form.add_prefix("DELETE")] = "on"
        data[formset.add_prefix("TOTAL_FORMS")] = 2
        submitted = inline.get_formset(self.request, self.room)(
            data, instance=self.room
        )

        self.assertTrue(submitted.is_valid(), submitted.errors)
        submitted.save()
        self.past.refresh_from_db()
        self.assertEqual(self.past.date, self.today - timedelta(days=1))
        self.assertFalse(RoomCancellation.objects.filter(pk=self.upcoming.pk))

    def test_rooms_cannot_be_managed_from_the_cancellation_form(self):
        widget = self.model_admin.get_form(self.request).base_fields["room"].widget

        self.assertFalse(widget.can_add_related)
        self.assertFalse(widget.can_change_related)
        self.assertFalse(widget.can_delete_related)

    def test_no_new_cancellations_in_the_past(self):
        form_class = self.model_admin.get_form(self.request)

        for date, valid in (
            (self.today - timedelta(days=1), False),
            (self.today, True),
        ):
            form = form_class({"room": self.room.pk, "date": date})
            self.assertEqual(form.is_valid(), valid, form.errors)


class RoomAdminTests(AdminTestCase):
    def form(self, room=None, **data):
        model_admin = admin.site.get_model_admin(Room)
        form_class = model_admin.get_form(self.request_for(self.superuser), room)
        return form_class({"name": "Room", **data}, instance=room)

    def test_an_address_is_either_complete_or_reported(self):
        full = {
            "address_street": "Street 1",
            "address_plz": 8000,
            "address_city": "City",
        }

        self.assertTrue(self.form().is_valid())
        self.assertEqual(
            set(self.form(address_street="Street 1").errors),
            {"address_plz", "address_city"},
        )
        room = self.form(**full).save()

        # emptying a field used to keep the old value without a word
        form = self.form(room, **{**full, "address_street": ""})
        self.assertEqual(set(form.errors), {"address_street"})

    def test_a_room_used_by_an_event_cannot_be_deleted(self):
        room = Room.objects.create(name="Room")
        Event.objects.create(room=room, date="2026-01-01")

        with self.assertRaises(ProtectedError):
            room.delete()

    def test_rooms_cannot_be_managed_from_the_event_form(self):
        model_admin = admin.site.get_model_admin(Event)
        form = model_admin.get_form(self.request_for(self.superuser))
        widget = form.base_fields["room"].widget

        self.assertFalse(widget.can_add_related)
        self.assertFalse(widget.can_change_related)
        self.assertFalse(widget.can_delete_related)


class SkillAdminTests(AdminTestCase):
    def test_styles_cannot_be_managed_from_the_dance_levels(self):
        request = self.request_for(self.superuser)
        skill_admin = admin.site.get_model_admin(Skill)
        inline = skill_admin.get_inline_instances(request)[0]
        widget = inline.get_formset(request).form.base_fields["style"].widget

        self.assertFalse(widget.can_add_related)
        self.assertFalse(widget.can_change_related)
        self.assertFalse(widget.can_delete_related)


class StyleAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.parent = Style.objects.create(name="Standard")
        self.child = Style.objects.create(name="Waltz", parent_style=self.parent)
        self.model_admin = admin.site.get_model_admin(Style)
        self.request = self.request_for(self.superuser)

    def may_delete(self, style):
        return self.model_admin.has_delete_permission(self.request, style)

    def test_only_unused_styles_can_be_deleted(self):
        self.assertFalse(self.may_delete(self.parent))
        self.assertTrue(self.may_delete(self.child))

        SkillDanceLevel.objects.create(
            skill=self.other.skill, style=self.child, level=1
        )
        self.assertFalse(self.may_delete(self.child))

        unused = Style.objects.create(name="Unused")
        course_type = CourseType.objects.create()
        course_type.styles.add(unused)
        self.assertFalse(self.may_delete(unused))
        self.assertNotIn("delete_selected", self.model_admin.get_actions(self.request))

    def test_a_style_cannot_be_below_itself(self):
        for parent in (self.parent, self.child):
            self.parent.parent_style = parent
            with self.assertRaises(ValidationError):
                self.parent.clean()

    def test_no_deleting_from_the_parent_selection(self):
        form = self.model_admin.get_form(self.request)

        self.assertFalse(form.base_fields["parent_style"].widget.can_delete_related)


class TeachAdminTests(AdminTestCase):
    def test_courses_cannot_be_managed_from_the_teach_form(self):
        model_admin = admin.site.get_model_admin(Teach)
        form = model_admin.get_form(self.request_for(self.superuser))
        widget = form.base_fields["course"].widget

        self.assertFalse(widget.can_add_related)
        self.assertFalse(widget.can_change_related)
        self.assertFalse(widget.can_delete_related)

    def test_there_is_no_teacher_welcome_page(self):
        self.assertFalse(admin.site.is_registered(TeacherWelcome))


class CmsPermissionTests(AdminTestCase):
    def test_global_permissions_only_go_to_groups(self):
        group = Group.objects.create(name="Editors")
        model_admin = admin.site.get_model_admin(GlobalPagePermission)
        request = self.request_for(self.superuser)

        with current_user(request.user):
            form_class = model_admin.get_form(request)
            without_group = form_class({"user": self.other.pk, "sites": [1]})
            form = form_class({"user": self.other.pk, "group": group.pk, "sites": [1]})

            self.assertFalse(without_group.is_valid())
            self.assertTrue(form.is_valid(), form.errors)
            self.assertIsNone(form.save().user)

    def test_page_permissions_only_go_to_groups(self):
        page = api.create_page("Page", "template_basic.html", "en")
        request = self.request_for(self.superuser)

        with current_user(request.user):
            for inline_class in PERMISSION_ADMIN_INLINES:
                inline = inline_class(type(page), admin.site)
                form = inline.get_formset(request, page)(instance=page).empty_form

                self.assertTrue(form.fields["user"].disabled, inline_class)
                self.assertTrue(form.fields["user"].widget.is_hidden)
                self.assertTrue(form.fields["group"].required)


class VoucherAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.purpose = VoucherPurpose.objects.create(name="Test")
        self.voucher = Voucher.objects.create(purpose=self.purpose, amount=10)
        self.used = Voucher.objects.create(purpose=self.purpose, amount=10, used=True)
        self.model_admin = admin.site.get_model_admin(Voucher)

    def user_with(self, *codenames):
        self.other.is_staff = True
        self.other.save()
        self.other.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="courses", codename__in=codenames
            )
        )
        return User.objects.get(pk=self.other.pk)

    def test_viewers_can_only_export_and_download(self):
        request = self.request_for(self.user_with("view_voucher"))

        self.assertEqual(
            set(self.model_admin.get_actions(request)),
            {"export_vouchers_csv", "export_vouchers_xlsx", "download_vouchers"},
        )

    def test_viewers_who_can_add_may_also_email(self):
        request = self.request_for(self.user_with("view_voucher", "add_voucher"))
        actions = self.model_admin.get_actions(request)

        self.assertIn("email_vouchers", actions)
        self.assertNotIn("mark_voucher_as_used", actions)

    def test_used_vouchers_are_read_only(self):
        request = self.request_for(self.superuser)

        self.assertTrue(self.model_admin.has_change_permission(request, self.voucher))
        self.assertFalse(self.model_admin.has_change_permission(request, self.used))
        self.assertFalse(self.model_admin.has_delete_permission(request, self.used))
        self.assertNotIn("delete_selected", self.model_admin.get_actions(request))
        self.client.force_login(self.superuser)
        url = reverse("admin:courses_voucher_change", args=[self.used.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {}).status_code, 403)

    def test_a_used_voucher_cannot_be_restored_to_unused(self):
        with reversion.create_revision():
            self.voucher.save()
        unused_version = Version.objects.get_for_object(self.voucher).get()
        self.voucher.mark_as_used()
        self.client.force_login(self.superuser)

        response = self.client.post(
            reverse(
                "admin:courses_voucher_revision",
                args=[self.voucher.pk, unused_version.pk],
            ),
            {"purpose": self.purpose.pk, "amount": 10},
        )

        self.assertEqual(response.status_code, 403)
        self.voucher.refresh_from_db()
        self.assertTrue(self.voucher.used)

    def test_generating_vouchers_needs_add_permission(self):
        url = reverse("courses:voucher_generation")

        self.client.force_login(self.user_with("view_voucher", "change_voucher"))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.user_with("add_voucher"))
        self.assertEqual(self.client.get(url).status_code, 200)


class EventAdminTests(AdminTestCase):
    def actions_for(self, *codenames):
        self.other.is_staff = True
        self.other.save()
        self.other.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="events", codename__in=codenames
            )
        )
        request = self.request_for(User.objects.get(pk=self.other.pk))
        return set(admin.site.get_model_admin(Event).get_actions(request))

    def test_viewers_cannot_copy_or_export(self):
        self.assertEqual(self.actions_for("view_event"), set())

    def test_copying_needs_add_and_exporting_needs_registrations(self):
        self.assertEqual(self.actions_for("view_event", "add_event"), {"copy_event"})
        self.assertEqual(
            self.actions_for("view_event", "view_eventregistration"),
            {"export_registrations_csv", "export_registrations_excel"},
        )

    def test_no_category_buttons_on_the_event_form(self):
        model_admin = admin.site.get_model_admin(Event)
        form = model_admin.get_form(self.request_for(self.superuser))
        widget = form.base_fields["category"].widget

        self.assertFalse(widget.can_add_related)
        self.assertFalse(widget.can_change_related)
        self.assertFalse(widget.can_delete_related)

    def test_only_unused_categories_can_be_deleted(self):
        used = EventCategory.objects.create(name="Used")
        unused = EventCategory.objects.create(name="Unused")
        Event.objects.create(name="Party", date=timezone.localdate(), category=used)
        model_admin = admin.site.get_model_admin(EventCategory)
        request = self.request_for(self.superuser)

        self.assertFalse(model_admin.has_delete_permission(request, used))
        self.assertTrue(model_admin.has_delete_permission(request, unused))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))


class PaymentAdminTests(AdminTestCase):
    def actions_for(self, model, *codenames):
        self.other.is_staff = True
        self.other.save()
        self.other.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="payment", codename__in=codenames
            )
        )
        request = self.request_for(User.objects.get(pk=self.other.pk))
        return set(admin.site.get_model_admin(model).get_actions(request))

    def test_viewers_cannot_run_actions(self):
        self.assertEqual(self.actions_for(Payment, "view_payment"), set())
        self.assertEqual(
            self.actions_for(SubscriptionPayment, "view_subscriptionpayment"), set()
        )

    def test_actions_need_change(self):
        self.assertIn("check_balance", self.actions_for(Payment, "change_payment"))
        self.assertIn(
            "raise_price_to_pay",
            self.actions_for(SubscriptionPayment, "change_subscriptionpayment"),
        )

    def test_links_are_added_and_removed_on_the_payment_only(self):
        request = self.request_for(self.superuser)
        page = admin.site.get_model_admin(SubscriptionPayment)

        self.assertFalse(page.has_add_permission(request))
        self.assertFalse(page.has_delete_permission(request))
        self.assertNotIn("delete_selected", page.get_actions(request))
        self.assertEqual(page.get_form(request).base_fields, {})
        self.assertIn("raise_price_to_pay", page.get_actions(request))
        [inline] = admin.site.get_model_admin(Payment).get_inline_instances(request)
        self.assertTrue(inline.has_add_permission(request, None))
        self.assertTrue(inline.has_delete_permission(request))

    def test_payments_cannot_be_added_by_hand(self):
        model_admin = admin.site.get_model_admin(Payment)

        self.assertFalse(
            model_admin.has_add_permission(self.request_for(self.superuser))
        )


class FinanceFileAdminTests(AdminTestCase):
    def test_processed_files_stay_as_they_were(self):
        processed = FinanceFile.objects.create(name="old", processed=True)
        pending = FinanceFile(name="new", processed=False)
        model_admin = admin.site.get_model_admin(FinanceFile)
        request = self.request_for(self.superuser)

        self.assertIn("processed", model_admin.get_readonly_fields(request))
        self.assertFalse(model_admin.has_change_permission(request, processed))
        self.assertFalse(model_admin.has_delete_permission(request, processed))
        self.assertTrue(model_admin.has_change_permission(request, pending))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))


class PayrexxGatewayAdminTests(AdminTestCase):
    def test_read_only_even_for_superusers(self):
        model_admin = admin.site.get_model_admin(PayrexxGateway)
        request = self.request_for(self.superuser)

        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))
        self.assertEqual(model_admin.get_actions(request), {})


class SubscriptionDeletionTests(AdminTestCase):
    def test_subscriptions_are_rejected_not_deleted(self):
        request = self.request_for(self.superuser)
        model_admin = admin.site.get_model_admin(Subscribe)

        self.assertFalse(model_admin.has_delete_permission(request))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))
        inline = SubscribeInlineForUser(User, admin.site)
        self.assertFalse(inline.get_formset(request, self.other).can_delete)


class PartnerAdminTests(AdminTestCase):
    def test_only_partners_without_courses_can_be_deleted(self):
        used = Partner.objects.create(name="Used", url="https://example.invalid")
        unused = Partner.objects.create(name="Unused", url="https://example.invalid")
        Course.objects.create(
            name="Course",
            partner=used,
            offering=Offering.objects.create(
                name="Offering",
                period=Period.objects.create(
                    date_from="2026-01-01", date_to="2026-02-01"
                ),
            ),
            type=CourseType.objects.create(),
            subscription_type=CourseSubscriptionType.REGULAR,
        )
        model_admin = admin.site.get_model_admin(Partner)
        request = self.request_for(self.superuser)

        self.assertFalse(model_admin.has_delete_permission(request, used))
        self.assertTrue(model_admin.has_delete_permission(request, unused))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))


class FaqAdminTests(AdminTestCase):
    def test_no_group_buttons_on_the_question_form(self):
        model_admin = admin.site.get_model_admin(Question)
        form = model_admin.get_form(self.request_for(self.superuser))
        widget = form.base_fields["question_group"].widget

        self.assertFalse(widget.can_add_related)
        self.assertFalse(widget.can_change_related)
        self.assertFalse(widget.can_delete_related)


class GroupEmailAdminTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.group_email = GroupEmail()
        self.group_email.set_current_language("en")
        self.group_email.subject = "Hello"
        self.group_email.message = "Text"
        self.group_email.schedule_send = timezone.now()
        self.group_email.save()
        self.model_admin = admin.site.get_model_admin(GroupEmail)

    def test_viewers_can_neither_change_nor_copy(self):
        self.other.is_staff = True
        self.other.save()
        self.other.user_permissions.set(
            Permission.objects.filter(codename="view_groupemail")
        )
        request = self.request_for(User.objects.get(pk=self.other.pk))

        self.assertFalse(self.model_admin.has_change_permission(request))
        self.assertFalse(
            self.model_admin.has_change_permission(request, self.group_email)
        )
        self.assertEqual(self.model_admin.get_actions(request), {})

    def test_sent_emails_stay(self):
        sent = Email.objects.create(to="a@example.invalid", from_email="b@tq.invalid")
        GeneratedIndividualEmail.objects.create(email=sent, source=self.group_email)
        request = self.request_for(self.superuser)

        self.assertFalse(
            self.model_admin.has_change_permission(request, self.group_email)
        )
        self.assertFalse(
            self.model_admin.has_delete_permission(request, self.group_email)
        )
        self.assertNotIn("delete_selected", self.model_admin.get_actions(request))

    def test_recipients_are_reached_through_the_sent_count(self):
        sent = Email.objects.create(
            to="a@example.invalid", from_email="b@tq.invalid", status=0
        )
        GeneratedIndividualEmail.objects.create(email=sent, source=self.group_email)
        request = self.request_for(self.superuser)
        recipients = admin.site.get_model_admin(GeneratedIndividualEmail)
        self.client.force_login(self.superuser)

        self.assertEqual(recipients.get_model_perms(request), {})
        link = self.model_admin.status(self.group_email)
        self.assertIn("1/1 sent", link)
        response = self.client.get(link.split('"')[1])
        self.assertContains(response, "a@example.invalid")

    def test_a_copy_is_not_scheduled(self):
        original = self.group_email.pk

        copy_group_email(self.group_email)

        copy = GroupEmail.objects.exclude(pk=original).get()
        self.assertIsNone(copy.schedule_send)
        self.assertIsNotNone(GroupEmail.objects.get(pk=original).schedule_send)

    def test_buttons_next_to_group_and_reply_address(self):
        form = self.model_admin.get_form(self.request_for(self.superuser))
        group = form.base_fields["target_group"].widget
        reply_to = form.base_fields["reply_to"].widget

        self.assertFalse(group.can_add_related)
        self.assertFalse(group.can_change_related)
        self.assertFalse(group.can_delete_related)
        self.assertTrue(reply_to.can_add_related)
        self.assertFalse(reply_to.can_change_related)
        self.assertFalse(reply_to.can_delete_related)


class SentMailAdminTests(AdminTestCase):
    def test_read_only_even_for_superusers(self):
        request = self.request_for(self.superuser)

        for model in (Email, Attachment, Log):
            model_admin = admin.site.get_model_admin(model)

            self.assertFalse(model_admin.has_add_permission(request), model)
            self.assertFalse(model_admin.has_change_permission(request), model)
            self.assertFalse(model_admin.has_delete_permission(request), model)
            self.assertNotIn("delete_selected", model_admin.get_actions(request))

    def test_attachments_and_logs_are_not_in_the_menu(self):
        request = self.request_for(self.superuser)

        for model in (Attachment, Log):
            model_admin = admin.site.get_model_admin(model)
            self.assertEqual(model_admin.get_model_perms(request), {}, model)

    def test_viewers_can_requeue_and_resend_but_not_edit(self):
        mail = Email.objects.create(
            to="a@example.invalid", from_email="b@tq.invalid", status=0
        )
        self.other.is_staff = True
        self.other.save()
        self.other.user_permissions.set(
            Permission.objects.filter(codename="view_email")
        )
        viewer = User.objects.get(pk=self.other.pk)
        model_admin = admin.site.get_model_admin(Email)
        self.assertIn("requeue", model_admin.get_actions(self.request_for(viewer)))
        self.client.force_login(viewer)

        url = reverse("admin:post_office_email_change", args=[mail.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        with patch.object(Email, "dispatch") as dispatch:
            self.client.post(reverse("admin:resend", args=[mail.pk]))
        dispatch.assert_called_once()


class PeriodicTaskAdminTests(AdminTestCase):
    def test_schedules_can_only_be_added_from_the_task_form(self):
        model_admin = admin.site.get_model_admin(PeriodicTask)
        form = model_admin.get_form(self.request_for(self.superuser))

        for name in ("interval", "crontab", "solar", "clocked"):
            widget = form.base_fields[name].widget
            self.assertTrue(widget.can_add_related, name)
            self.assertFalse(widget.can_change_related, name)
            self.assertFalse(widget.can_delete_related, name)

    def test_only_unused_schedules_can_be_deleted(self):
        used = IntervalSchedule.objects.create(every=1, period="days")
        unused = IntervalSchedule.objects.create(every=2, period="days")
        PeriodicTask.objects.create(name="task", task="task", interval=used)
        model_admin = admin.site.get_model_admin(IntervalSchedule)
        request = self.request_for(self.superuser)

        self.assertFalse(model_admin.has_delete_permission(request, used))
        self.assertTrue(model_admin.has_delete_permission(request, unused))
        self.assertNotIn("delete_selected", model_admin.get_actions(request))


class SiteAndSocialAdminTests(AdminTestCase):
    def test_there_are_no_social_account_pages(self):
        for model in (SocialAccount, SocialApp, SocialToken):
            self.assertFalse(admin.site.is_registered(model), model)

    def test_sites_can_only_be_edited(self):
        model_admin = admin.site.get_model_admin(Site)
        request = self.request_for(self.superuser)

        self.assertTrue(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))


class ShortLinkAdminTests(AdminTestCase):
    def test_source_and_destination_can_only_be_added_from_a_link(self):
        model_admin = admin.site.get_model_admin(ShortLink)
        form = model_admin.get_form(self.request_for(self.superuser))

        for name in ("source", "destination"):
            widget = form.base_fields[name].widget
            self.assertTrue(widget.can_add_related, name)
            self.assertFalse(widget.can_change_related, name)
            self.assertFalse(widget.can_delete_related, name)


class SurveyTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        self.survey = Survey.objects.create(name="Survey")
        self.instance = SurveyInstance.objects.create(
            survey=self.survey, user=self.other
        )

    def staff_with(self, *codenames):
        self.other.is_staff = True
        self.other.save()
        self.other.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="survey", codename__in=codenames
            )
        )
        return User.objects.get(pk=self.other.pk)

    def actions_for(self, model, *codenames):
        request = self.request_for(self.staff_with(*codenames))
        return set(admin.site.get_model_admin(model).get_actions(request))

    def test_actions_need_more_than_viewing(self):
        self.assertEqual(self.actions_for(SurveyInstance, "view_surveyinstance"), set())
        self.assertEqual(
            self.actions_for(SurveyInstance, "change_surveyinstance"),
            {"let_url_expire_now"},
        )
        self.assertEqual(
            self.actions_for(Survey, "view_survey"), {"export_surveys_xlsx"}
        )
        self.assertIn("copy_survey", self.actions_for(Survey, "add_survey"))

    def test_outsiders_cannot_hide_reviews(self):
        answer = Answer.objects.create(survey_instance=self.instance, value="Nice")
        self.client.force_login(User.objects.create(username="outsider"))

        response = self.client.post(
            reverse("survey:results", args=[self.survey.pk]),
            {"answer": answer.pk, "hide_answer": "true", "comment": "x"},
        )

        self.assertEqual(response.status_code, 403)
        answer.refresh_from_db()
        self.assertFalse(answer.hide_from_public_reviews)

    def test_changed_answers_needs_view_answer(self):
        url = reverse("survey:changed_answers")

        self.client.force_login(self.staff_with())
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.staff_with("view_answer"))
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_an_expired_link_takes_no_answers(self):
        question = SurveyQuestion.objects.create(name="Question")
        SurveyInstance.objects.filter(pk=self.instance.pk).update(
            url_expire_date=timezone.now() - timedelta(minutes=1)
        )

        response = self.client.post(
            self.instance.create_url(), {f"{question.pk}": "Late"}
        )

        self.assertTrue(response.context["expired"])
        self.assertFalse(self.instance.answers.exists())

    def test_an_answered_question_keeps_its_wording(self):
        group = QuestionGroup.objects.create(name="Group", survey=self.survey)
        question = SurveyQuestion.objects.create(
            name="Question", text="Before", question_group=group
        )
        choice = Choice.objects.create(question=question, value="a", label="A")
        request = self.request_for(self.superuser)
        question_admin = admin.site.get_model_admin(SurveyQuestion)
        choices = question_admin.get_inline_instances(request, question)[0]
        self.assertTrue(choices.has_change_permission(request, question))

        Answer.objects.create(
            survey_instance=self.instance, question=question, value=choice.value
        )
        form_class = question_admin.get_form(request, question, change=True)
        form = form_class(
            data={
                "name": "Question",
                "question_group": QuestionGroup.objects.create(name="Other").pk,
                "type": "s",
                "text": "After",
                "position": 1,
            },
            instance=question,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        question = SurveyQuestion.objects.get(pk=question.pk)
        self.assertEqual((question.text, question.position), ("Before", 1))
        self.assertEqual(question.question_group, group)

        group_admin = admin.site.get_model_admin(QuestionGroup)
        group_form = group_admin.get_form(request, group, change=True)
        self.assertTrue(group_form(instance=group).fields["survey"].disabled)
        self.assertNotEqual(question.type, "s")
        self.assertFalse(choices.has_add_permission(request, question))
        self.assertFalse(choices.has_change_permission(request, question))
        self.assertFalse(choices.has_delete_permission(request, question))
        self.assertFalse(question_admin.has_delete_permission(request, question))

    def test_a_missing_language_can_be_added_to_an_answered_question(self):
        group = QuestionGroup.objects.create(name="Group", survey=self.survey)
        question = SurveyQuestion(name="Question", question_group=group)
        question.set_current_language("en")
        question.text = "English"
        question.save()
        Answer.objects.create(
            survey_instance=self.instance, question=question, value="x"
        )

        def form(**data):
            request = RequestFactory().get("/", {"language": "de"})
            request.user = self.superuser
            question_admin = admin.site.get_model_admin(SurveyQuestion)
            fresh = SurveyQuestion.objects.get(pk=question.pk)
            fresh.set_current_language("de")
            form_class = question_admin.get_form(request, fresh, change=True)
            return form_class(
                data={"name": "Question", "position": 0, **data}, instance=fresh
            )

        # leaving the missing language empty stores nothing for it
        untouched = form()
        self.assertTrue(untouched.is_valid(), untouched.errors)
        untouched.save()
        self.assertEqual(
            list(question.translations.values_list("text")), [("English",)]
        )
        self.assertIn("text", form(note="Only a note").errors)

        added = form(text="Deutsch")
        self.assertTrue(added.is_valid(), added.errors)
        added.save()
        self.assertTrue(form().fields["text"].disabled)

    def test_one_language_of_a_used_record_does_not_crash_deletion(self):
        request = self.request_for(self.superuser)
        for model in (Style, Partner, EventCategory, GroupEmail):
            translation = model._parler_meta.root_model(master=model(pk=1))
            model_admin = admin.site.get_model_admin(model)
            self.assertTrue(model_admin.has_delete_permission(request, translation))

    def test_early_signup_can_be_enabled_on_offerings(self):
        offering = Offering.objects.create(
            name="Offering",
            type=OfferingType.REGULAR,
            early_signup=False,
            period=Period.objects.create(
                date_from=timezone.localdate(), date_to=timezone.localdate()
            ),
        )
        request = self.request_for(self.superuser)

        enable_early_signup(None, request, Offering.objects.filter(pk=offering.pk))

        offering.refresh_from_db()
        self.assertTrue(offering.early_signup)


class OlderHoleTests(AdminTestCase):
    def setUp(self):
        super().setUp()
        period = Period.objects.create(date_from="2026-01-01", date_to="2026-02-01")
        offering = Offering.objects.create(name="Offering", period=period)
        course_type = CourseType.objects.create()
        self.own, self.foreign = (
            Course.objects.create(
                name=name,
                offering=offering,
                type=course_type,
                subscription_type=CourseSubscriptionType.REGULAR,
            )
            for name in ("Own", "Foreign")
        )
        self.teacher = User.objects.create(username="teacher")
        Teach.objects.create(teacher=self.teacher, course=self.own)
        start = timezone.now() - timedelta(days=1)
        self.lesson = LessonOccurrence.objects.create(
            course=self.foreign, start=start, end=start + timedelta(hours=1)
        )

    def test_teachers_only_edit_lessons_of_their_own_course(self):
        self.client.force_login(self.teacher)

        response = self.client.post(
            reverse("payment:course_teacher_presence", args=[self.own.pk]),
            {"teacher": self.other.pk, "lesson": self.lesson.pk},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(self.lesson.teachers.exists())

    def test_merging_accounts_keeps_their_history(self):
        alias = User.objects.create(username="alias", email="alias@example.invalid")
        LessonOccurrenceTeach.objects.create(
            lesson_occurrence=self.lesson, teacher=alias
        )
        Attendance.objects.create(
            lesson_occurrence=self.lesson, user=alias, role="l", state="present"
        )

        merge_duplicate_users({self.other.pk: [alias.pk]})

        self.assertEqual(list(self.lesson.teachers.all()), [self.other])
        self.assertEqual(self.lesson.attendances.get().user, self.other)

    def test_survey_results_need_a_released_survey(self):
        survey = Survey.objects.create(name="Survey")
        url = reverse("survey:results", args=[survey.pk]) + f"?course_id={self.own.pk}"
        self.client.force_login(self.teacher)

        self.assertEqual(self.client.get(url).status_code, 403)
        survey.teachers_allowed = True
        survey.save()
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_room_codes_of_other_rooms_stay_hidden(self):
        own_room, other_room = (
            Room.objects.create(name=name, address=Address.objects.create(plz=8000))
            for name in ("A", "B")
        )
        Course.objects.filter(pk=self.own.pk).update(room=own_room)
        today = timezone.localdate()
        codes = [
            RoomAccessCode.objects.create(
                room=room,
                code="1234",
                valid_from=today,
                valid_until=today,
                visibility=RoomAccessCode.Visibility.RESPONSIBLE,
                display_format=RoomAccessCode.DisplayFormat.PLAIN,
            )
            for room in (own_room, other_room)
        ]
        self.client.force_login(self.teacher)

        statuses = [
            self.client.post(
                reverse("courses:reveal_room_access_code", args=[code.pk]),
                {"course_id": self.own.pk},
                content_type="application/json",
            ).status_code
            for code in codes
        ]

        self.assertEqual(statuses, [200, 403])

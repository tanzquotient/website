from allauth.account.models import EmailAddress
from cms import api
from cms.admin.permissionadmin import PERMISSION_ADMIN_INLINES
from cms.models import GlobalPagePermission, PageUser, PageUserGroup
from cms.utils.permissions import current_user
from django.contrib import admin
from django.contrib.auth.models import Group, Permission, User
from django.contrib.auth.signals import user_logged_in
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django_celery_results.models import GroupResult, TaskResult

from courses.models import UserProfile
from groups.admin.tq_user_admin import EmailAddressInline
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

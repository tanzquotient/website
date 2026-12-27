"""Tests of the student status: the Switch edu-ID integration
(tq_website/views/oidc.py and courses/services/edu_id.py), with the requests to
Switch edu-ID mocked, and the validity granted manually by staff."""

import base64
import json
import time
from datetime import timedelta
from typing import ClassVar
from unittest import mock

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import Permission, User
from django.contrib.messages import get_messages
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from post_office.models import EmailTemplate

from courses.models import StudentValidityGrant, SwitchData
from courses.models.user_profile import EDU_ID_STUDENT_VALIDITY
from courses.services import edu_id, student_status
from tq_website.views import oidc

IDP_CONFIG = {
    "issuer": "https://idp.example",
    "authorization_endpoint": "https://idp.example/authorize",
    "token_endpoint": "https://idp.example/token",
    "userinfo_endpoint": "https://idp.example/userinfo",
}
VERIFIED = "https://eduid.ch/def/loa2"


class _Response:
    def __init__(self, data: dict) -> None:
        self.data = data
        self.text = json.dumps(data)

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self.data


def _jwt(claims: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return f"header.{payload.decode()}.signature"


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class EduIdTestCase(TestCase):
    def setUp(self) -> None:
        oidc.cache.set(oidc._IDP_CONFIG_CACHE_KEY, IDP_CONFIG)

    def create_user(
        self, username="staff", email="staff@example.com", verified=True, **kwargs
    ) -> User:
        kwargs.setdefault("is_staff", True)
        user = User.objects.create_user(
            username=username, email=email, password="pw", **kwargs
        )
        EmailAddress.objects.create(
            user=user, email=email, verified=verified, primary=True
        )
        return user

    def sign_in(self, email="staff@example.com") -> None:
        self.client.post(reverse("new_login"), {"login": email, "password": "pw"})

    def link(self, user: User, unique_id: str) -> SwitchData:
        return SwitchData.objects.create(
            user_profile=user.profile,
            swiss_edu_person_unique_id=unique_id,
            given_name="Ann",
            family_name="Example",
        )

    def flow(
        self,
        mode: str,
        edu_id_sub="E1",
        email="new@example.com",
        next_url=None,
        affiliations=("student@ethz.ch",),
        affiliation_mails=(),
        levels=(),
        id_claims=None,
        tokens=None,
        **userinfo_extra,
    ):
        """Run a flow through oidc_login_view, Switch (mocked) and the callback,
        and return the last response."""
        url = f"{reverse('oidc_login')}?mode={mode}"
        if next_url:
            url += f"&next={next_url}"
        response = self.client.get(url)
        if response.status_code != 302 or not response.url.startswith(
            IDP_CONFIG["authorization_endpoint"]
        ):
            return response

        flow = self.client.session[oidc._FLOW_SESSION_KEY]
        id_token = {
            "iss": IDP_CONFIG["issuer"],
            "aud": settings.OIDC_CLIENT_ID,
            "exp": time.time() + 100,
            "nonce": flow["nonce"],
            "sub": edu_id_sub,
            **(id_claims or {}),
        }
        userinfo = {
            "sub": edu_id_sub,
            "swissEduPersonUniqueID": f"{edu_id_sub}@eduid.ch",
            "given_name": "Ann",
            "family_name": "Example",
            "email": email,
            "email_verified": True,
            "swissEduIDLinkedAffiliation": list(affiliations),
            "swissEduIDLinkedAffiliationMail": list(affiliation_mails),
            "swissEduIDAssuranceLevel": list(levels),
            "swissEduIDAssociatedMail": "associated@example.com",
            **userinfo_extra,
        }
        if tokens is None:
            tokens = {"access_token": "access", "id_token": _jwt(id_token)}

        def fake_request(method, url, **kwargs):
            return _Response(
                tokens if url == IDP_CONFIG["token_endpoint"] else userinfo
            )

        with mock.patch.object(oidc.requests, "request", side_effect=fake_request):
            return self.client.get(
                f"{reverse('oidc_callback')}?code=code&state={flow['state']}"
            )


class EduIdClaimsTests(TestCase):
    base: ClassVar[dict] = {
        "swissEduPersonUniqueID": "1@eduid.ch",
        "given_name": "Ann",
        "family_name": "Example",
        "email": "Ann@Example.com",
    }

    def test_required_claims(self):
        with self.assertRaises(ValueError):
            edu_id.EduIdClaims.from_userinfo({**self.base, "given_name": ""})

    def test_unverified_email_is_rejected(self):
        with self.assertRaises(ValueError):
            edu_id.EduIdClaims.from_userinfo({**self.base, "email_verified": False})

    def test_list_claims_and_verified_emails(self):
        claims = edu_id.EduIdClaims.from_userinfo(
            {
                **self.base,
                "swissEduIDLinkedAffiliation": "student@ethz.ch",
                "swissEduIDLinkedAffiliationMail": "ANN@ETHZ.CH",
                "swissEduIDAssociatedMail": ["other@example.com"],
            }
        )
        self.assertEqual(claims.affiliations, ["student@ethz.ch"])
        self.assertEqual(claims.verified_emails, ["ann@ethz.ch", "ann@example.com"])

    def test_name_verified_needs_both_names(self):
        def name_verified(levels):
            return edu_id.EduIdClaims.from_userinfo(
                {**self.base, "swissEduIDAssuranceLevel": levels}
            ).name_verified

        self.assertFalse(name_verified([f"givenName:{VERIFIED}"]))
        self.assertTrue(name_verified([f"givenName:{VERIFIED}", f"surname:{VERIFIED}"]))


class StartAndCallbackTests(EduIdTestCase):
    def test_invalid_requests(self):
        response = self.client.get(f"{reverse('oidc_login')}?mode=nope")
        self.assertEqual(response.status_code, 400)
        response = self.client.get(
            f"{reverse('oidc_login')}?mode=login&next=https://evil.example/"
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.get(f"{reverse('oidc_callback')}?code=code&state=x")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.context["continue_url"], reverse("new_login"))

    def test_switch_unreachable(self):
        oidc.cache.clear()
        with mock.patch.object(
            oidc.requests,
            "request",
            side_effect=oidc.requests.exceptions.ConnectionError("down"),
        ):
            response = self.client.get(f"{reverse('oidc_login')}?mode=login")
        self.assertEqual(response.status_code, 500)

    def test_cancelled_at_switch(self):
        self.client.get(f"{reverse('oidc_login')}?mode=login")
        response = self.client.get(f"{reverse('oidc_callback')}?error=access_denied")
        self.assertRedirects(
            response, reverse("new_login"), fetch_redirect_response=False
        )

    def test_callback_replay_is_rejected(self):
        self.client.get(f"{reverse('oidc_login')}?mode=login")
        state = self.client.session[oidc._FLOW_SESSION_KEY]["state"]
        self.client.get(f"{reverse('oidc_callback')}?error=access_denied")
        response = self.client.get(
            f"{reverse('oidc_callback')}?code=code&state={state}"
        )
        self.assertEqual(response.status_code, 400)

    def test_bad_tokens_and_claims(self):
        cases = [
            {"tokens": {"id_token": "x"}},
            {"id_claims": {"nonce": "other"}},
            {"id_claims": {"aud": "someone-else"}},
            {"id_claims": {"exp": time.time() - 1000}},
            {"id_claims": {"iss": "https://evil.example"}},
            {"sub": "different"},
            {"swissEduPersonUniqueID": ""},
            {"email_verified": False},
        ]
        for case in cases:
            with self.subTest(case=case):
                response = self.flow("signup", **case)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.context["result"], "error")
        self.assertFalse(SwitchData.objects.exists())
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

    def test_signed_in_user_starting_sign_in_is_redirected(self):
        self.create_user()
        self.sign_in()
        response = self.client.get(
            f"{reverse('oidc_login')}?mode=login&next=/en/courses/"
        )
        self.assertRedirects(response, "/en/courses/", fetch_redirect_response=False)

    def test_account_mode_must_finish_as_the_same_user(self):
        user = self.create_user()
        self.sign_in()
        self.client.get(f"{reverse('oidc_login')}?mode=link")
        session = self.client.session
        flow = session[oidc._FLOW_SESSION_KEY]
        flow["user_id"] = user.pk + 1
        session[oidc._FLOW_SESSION_KEY] = flow
        session.save()
        response = self.client.get(
            f"{reverse('oidc_callback')}?code=code&state={flow['state']}"
        )
        self.assertEqual(response.status_code, 403)

    def test_signed_out_link_asks_to_sign_in_first(self):
        response = self.client.get(f"{reverse('oidc_login')}?mode=link")
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response.url)


class SignInAndSignupTests(EduIdTestCase):
    def test_login_without_account_shows_options(self):
        response = self.flow("login", next_url="/en/courses/")
        self.assertEqual(response.context["result"], "no_account")
        self.assertFalse(User.objects.filter(email="new@example.com").exists())
        self.assertIn("mode=signup", response.context["signup_url"])
        self.assertIn("next=%2Fen%2Fcourses%2F", response.context["signup_url"])
        login_page = self.client.get(response.context["login_url"])
        self.assertContains(login_page, f'value="{reverse("oidc_login")}?mode=link"')

    def test_signup_creates_account(self):
        response = self.flow(
            "signup",
            affiliation_mails=["Ann@ETHZ.ch"],
            levels=[f"givenName:{VERIFIED}", f"surname:{VERIFIED}"],
        )
        self.assertRedirects(
            response, reverse("edit_profile"), fetch_redirect_response=False
        )
        user = User.objects.get(email="new@example.com")
        self.assertFalse(user.has_usable_password())
        switch_data = user.profile.switch_data
        self.assertEqual(switch_data.swiss_edu_person_unique_id, "E1@eduid.ch")
        self.assertEqual(switch_data.affiliations, ["student@ethz.ch"])
        self.assertTrue(switch_data.name_verified)
        self.assertEqual(
            user.profile.student_validity,
            timezone.localdate() + EDU_ID_STUDENT_VALIDITY,
        )
        self.assertEqual(
            {(a.email, a.verified, a.primary) for a in user.emailaddress_set.all()},
            {("new@example.com", True, True), ("ann@ethz.ch", True, False)},
        )
        self.assertFalse(
            EmailAddress.objects.filter(email="associated@example.com").exists()
        )

    def test_signup_and_login_reuse_the_account(self):
        self.flow("signup")
        self.client.logout()
        accounts = User.objects.count()
        response = self.flow("login", next_url="/en/courses/")
        self.assertRedirects(response, "/en/courses/", fetch_redirect_response=False)
        self.client.logout()
        response = self.flow("signup")
        self.assertEqual(User.objects.count(), accounts)
        # The "you already have an account" message.
        self.assertTrue(
            any(m.level == messages.INFO for m in get_messages(response.wsgi_request))
        )

    def test_non_student_gets_no_validity(self):
        self.flow("signup", affiliations=())
        user = User.objects.get(email="new@example.com")
        self.assertIsNone(user.profile.student_validity)

    def test_sign_in_updates_stored_claims(self):
        self.flow("signup")
        switch_data = SwitchData.objects.get()
        first_verified_at = switch_data.verified_at
        self.client.logout()
        self.flow("login", affiliations=("staff@ethz.ch",))
        switch_data.refresh_from_db()
        self.assertEqual(switch_data.affiliations, ["staff@ethz.ch"])
        self.assertGreater(switch_data.verified_at, first_verified_at)

    def test_login_matches_single_verified_owner(self):
        user = self.create_user(email="old@example.com")
        response = self.flow("login", email="OLD@example.com")
        self.assertEqual(response.wsgi_request.user, user)
        self.assertTrue(User.objects.get(pk=user.pk).profile.has_edu_id())

    def test_match_by_university_address_keeps_primary(self):
        user = self.create_user(email="ann@ethz.ch")
        response = self.flow(
            "login", email="private@example.com", affiliation_mails=["ANN@ethz.ch"]
        )
        self.assertEqual(response.wsgi_request.user, user)
        user.refresh_from_db()
        self.assertEqual(user.email, "ann@ethz.ch")
        self.assertEqual(
            EmailAddress.objects.get(user=user, primary=True).email, "ann@ethz.ch"
        )
        self.assertTrue(
            EmailAddress.objects.get(user=user, email="private@example.com").verified
        )

    def test_ambiguous_matches_are_rejected(self):
        unverified = self.create_user("a", "unverified@example.com", verified=False)
        User.objects.create_user(username="legacy", email="legacy@example.com")
        self.create_user("b", "b@example.com")
        self.create_user("c", "c@ethz.ch")
        cases = [
            {"email": unverified.email},
            {"email": "legacy@example.com"},
            {"email": "b@example.com", "affiliation_mails": ["c@ethz.ch"]},
        ]
        for case in cases:
            with self.subTest(case=case):
                response = self.flow("signup", **case)
                self.assertEqual(response.status_code, 409)
        self.assertFalse(SwitchData.objects.exists())

    def test_inactive_account(self):
        self.create_user(email="old@example.com", is_active=False)
        response = self.flow("login", email="old@example.com")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(SwitchData.objects.exists())


class AccountModeTests(EduIdTestCase):
    def test_link_relink_and_renew(self):
        self.create_user()
        self.sign_in()
        response = self.flow("link", edu_id_sub="L1", affiliations=())
        self.assertEqual(response.context["result"], "linked")
        self.assertFalse(response.context["is_student"])
        self.assertContains(response, "https://eduid.ch/account/organisations")
        response = self.flow("link", edu_id_sub="L1")
        self.assertRedirects(
            response, reverse("profile"), fetch_redirect_response=False
        )
        response = self.flow("renew", edu_id_sub="L1")
        self.assertEqual(response.context["result"], "renewed")
        self.assertTrue(response.context["is_student"])
        self.assertNotContains(response, "https://eduid.ch/account/organisations")
        response = self.flow("renew", edu_id_sub="L1", affiliations=())
        self.assertFalse(response.context["is_student"])
        self.assertContains(response, "https://eduid.ch/account/organisations")
        response = self.flow("renew", edu_id_sub="OTHER")
        self.assertEqual(response.status_code, 400)

    def test_renew_without_link_goes_to_profile(self):
        self.create_user()
        self.sign_in()
        response = self.client.get(f"{reverse('oidc_login')}?mode=renew")
        self.assertRedirects(
            response, reverse("profile"), fetch_redirect_response=False
        )

    def test_link_verifies_own_unverified_address(self):
        user = self.create_user()
        EmailAddress.objects.create(user=user, email="ann@ethz.ch", verified=False)
        self.sign_in()
        response = self.flow(
            "link", email="staff@example.com", affiliation_mails=["ann@ethz.ch"]
        )
        self.assertEqual(response.context["result"], "linked")
        self.assertTrue(EmailAddress.objects.get(email="ann@ethz.ch").verified)

    def test_address_on_other_account_blocks_linking(self):
        other = User.objects.create_user(username="other", email="other@example.com")
        EmailAddress.objects.create(user=other, email="ann@ethz.ch", verified=False)
        self.create_user()
        self.sign_in()
        response = self.flow("link", edu_id_sub="L8", affiliation_mails=["ann@ethz.ch"])
        self.assertContains(response, "ann@ethz.ch", status_code=409)
        self.assertFalse(SwitchData.objects.exists())
        # A linked account is blocked at sign-in as well.
        self.flow("link", edu_id_sub="L8")
        self.client.logout()
        response = self.flow(
            "login", edu_id_sub="L8", affiliation_mails=["ann@ethz.ch"]
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_change_to_the_account_of_the_edu_id(self):
        owner = self.create_user()
        self.link(owner, "L1@eduid.ch")
        self.create_user("other", "other@example.com")
        self.sign_in("other@example.com")
        response = self.flow("link", edu_id_sub="L1")
        self.assertEqual(response.context["result"], "confirm_change_account")
        response = self.client.post(reverse("oidc_change_account"))
        self.assertEqual(response.context["result"], "account_changed")
        self.assertEqual(response.wsgi_request.user, owner)

    def test_link_to_inactive_account_of_the_edu_id(self):
        owner = self.create_user("owner", "owner@example.com", is_active=False)
        self.link(owner, "L7@eduid.ch")
        self.create_user()
        self.sign_in()
        response = self.flow("link", edu_id_sub="L7")
        self.assertEqual(response.status_code, 403)

    def test_change_account_guards(self):
        response = self.client.get(reverse("oidc_change_account"))
        self.assertEqual(response.status_code, 405)
        self.create_user()
        self.sign_in()
        response = self.client.post(reverse("oidc_change_account"))
        self.assertEqual(response.status_code, 400)

        other = self.create_user("other", "other@example.com")
        for expires, active, status in [(-1, True, 400), (100, False, 403)]:
            other.is_active = active
            other.save()
            session = self.client.session
            session[oidc._ACCOUNT_CHANGE_SESSION_KEY] = {
                "user_id": other.pk,
                "expires": time.time() + expires,
            }
            session.save()
            response = self.client.post(reverse("oidc_change_account"))
            self.assertEqual(response.status_code, status)


class PagesTests(EduIdTestCase):
    def test_login_page_offers_four_options(self):
        response = self.client.get(f"{reverse('new_login')}?next=/en/courses/")
        self.assertContains(response, "mode=login&amp;next=%2Fen%2Fcourses%2F")
        self.assertContains(response, "mode=signup&amp;next=%2Fen%2Fcourses%2F")
        self.assertContains(response, 'id="password_pane"')
        self.assertContains(response, reverse("account_signup"))
        response = self.client.post(
            reverse("new_login"), {"login": "nobody@example.com", "password": "x"}
        )
        self.assertContains(
            response, 'class="tab-pane fade show active" id="password_pane"'
        )

    def test_edu_id_account_sets_password_without_old_one(self):
        self.flow("signup")
        response = self.client.get(reverse("change_password"))
        self.assertNotContains(response, 'name="old_password"')
        password = "a-Long-pass-123"
        response = self.client.post(
            reverse("change_password"),
            {"new_password1": password, "new_password2": password},
        )
        self.assertTrue(response.context["success"])
        self.assertTrue(User.objects.get(email="new@example.com").has_usable_password())
        response = self.client.get(reverse("change_password"))
        self.assertContains(response, 'name="old_password"')

    def test_student_status_box(self):
        def render(user):
            return render_to_string(
                "user/snippets/student_status.html",
                {"user": User.objects.get(pk=user.pk)},
            )

        user = self.create_user()
        html = render(user)
        self.assertIn("mode=link", html)
        self.assertIn("bg-secondary", html)
        self.link(user, "S@eduid.ch")
        self.assertIn("mode=renew", render(user))
        user.profile.renew_student_validity()
        html = render(user)
        self.assertIn("bg-success", html)
        self.assertNotIn("mode=renew", html)
        user.profile.student_validity = timezone.localdate() + timedelta(days=10)
        user.profile.save()
        self.assertIn("mode=renew", render(user))
        not_staff = self.create_user("member", "member@example.com", is_staff=False)
        self.assertNotIn("oidc", render(not_staff))


class StudentStatusEmailTests(TestCase):
    def test_reminders_go_to_linked_active_staff_on_the_right_day(self):
        for name in ["student_status_expiring", "student_status_expired"]:
            EmailTemplate.objects.create(name=name, subject="s", content="c")
        today = timezone.localdate()

        def make(name, validity, is_staff=True, linked=True, is_active=True):
            user = User.objects.create_user(
                username=name,
                email=f"{name}@example.com",
                is_staff=is_staff,
                is_active=is_active,
            )
            user.profile.student_validity = validity
            user.profile.save()
            if linked:
                SwitchData.objects.create(
                    user_profile=user.profile,
                    swiss_edu_person_unique_id=name,
                    given_name="a",
                    family_name="b",
                )

        make("expiring", today + timedelta(days=30))
        make("later", today + timedelta(days=31))
        make("member", today + timedelta(days=30), is_staff=False)
        make("unlinked", today + timedelta(days=30), linked=False)
        make("inactive", today + timedelta(days=30), is_active=False)
        make("expired", today - timedelta(days=1))

        with mock.patch.object(student_status, "send_all_emails") as send:
            student_status.send_student_status_expiring_emails()
            self.assertEqual(
                [e["to"] for e in send.call_args.args[0]], ["expiring@example.com"]
            )
            student_status.send_student_status_expired_emails()
            self.assertEqual(
                [e["to"] for e in send.call_args.args[0]], ["expired@example.com"]
            )


class GrantStudentValidityTests(EduIdTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.admin = self.create_user("admin", "admin@example.com", is_superuser=True)
        self.user = User.objects.create_user("ann", "ann@example.com", "pw")
        self.sign_in("admin@example.com")
        self.url = reverse("admin:auth_user_changelist")

    def post(self, valid_until, motivation="Checked legi", grant=True):
        data = {
            "action": "grant_student_validity",
            "_selected_action": [self.user.pk],
            "valid_until": valid_until,
            "motivation": motivation,
        }
        if grant:
            data["grant"] = "1"
        return self.client.post(self.url, data)

    def test_shows_form(self):
        response = self.post("", grant=False)
        self.assertContains(response, 'name="motivation"')
        self.assertFalse(StudentValidityGrant.objects.exists())

    def test_grants_and_logs_issuer(self):
        valid_until = timezone.localdate() + timedelta(days=30)
        response = self.post(valid_until.isoformat())
        self.assertEqual(response.status_code, 302)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.student_validity, valid_until)
        grant = StudentValidityGrant.objects.get()
        self.assertEqual(
            (grant.user, grant.valid_until, grant.motivation, grant.issued_by),
            (self.user, valid_until, "Checked legi", self.admin),
        )
        change_page = self.client.get(
            reverse("admin:auth_user_change", args=[self.user.pk])
        )
        self.assertContains(change_page, "Checked legi")
        delete_page = self.client.get(
            reverse("admin:courses_studentvaliditygrant_delete", args=[grant.pk])
        )
        self.assertEqual(delete_page.status_code, 403)
        grant_page = self.client.get(
            reverse("admin:courses_studentvaliditygrant_change", args=[grant.pk])
        )
        self.assertContains(grant_page, "Checked legi")
        self.assertNotContains(grant_page, 'name="_save"')
        self.assertNotContains(change_page, 'name="profile-0-student_validity"')

    def test_rejects_invalid_input(self):
        today = timezone.localdate()
        for valid_until, motivation in [
            (today + EDU_ID_STUDENT_VALIDITY + timedelta(days=1), "Checked legi"),
            (today - timedelta(days=1), "Checked legi"),
            (today + timedelta(days=30), ""),
        ]:
            with self.subTest(valid_until=valid_until, motivation=motivation):
                response = self.post(valid_until.isoformat(), motivation)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)
        self.assertFalse(StudentValidityGrant.objects.exists())
        self.user.profile.refresh_from_db()
        self.assertIsNone(self.user.profile.student_validity)

    def test_requires_change_permission(self):
        viewer = self.create_user("viewer", "viewer@example.com")
        viewer.user_permissions.add(Permission.objects.get(codename="view_user"))
        self.client.logout()
        self.sign_in("viewer@example.com")
        self.post((timezone.localdate() + timedelta(days=30)).isoformat())
        self.assertFalse(StudentValidityGrant.objects.exists())

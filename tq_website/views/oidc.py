"""Sign-in, sign-up and student status verification with Switch edu-ID (OIDC).

oidc_login_view stores the flow in the session and redirects to Switch edu-ID,
which redirects back to oidc_callback_view. The callback exchanges the code for
the user's claims and then acts according to the flow's mode:

- login: sign in to the account linked to the edu-ID, or to the single account
  that has one of its verified email addresses. Never creates an account, to avoid
  duplicates for people who registered with another email address.
- signup: like login, but creates an account if none matches.
- link: link the edu-ID to the signed-in account. If the edu-ID is linked to
  another account, offer to sign in to that one (oidc_change_account_view).
- renew: refresh the student status of the signed-in, linked account.

The account logic is in courses.services.edu_id.
"""

import base64
import functools
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from enum import StrEnum
from urllib.parse import urlencode

import requests
from allauth.account.utils import perform_login
from allauth.account.views import LoginView
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.models import User
from django.contrib.auth.views import redirect_to_login
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from courses.models import SwitchData
from courses.services import edu_id
from courses.views import PROFILE_REVIEW_SESSION_KEY

log = logging.getLogger("tq")


class Mode(StrEnum):
    LOGIN = "login"
    SIGNUP = "signup"
    LINK = "link"
    RENEW = "renew"


# Modes for signed-out users, and for signed-in users.
_SIGN_IN_MODES = (Mode.LOGIN, Mode.SIGNUP)
_ACCOUNT_MODES = (Mode.LINK, Mode.RENEW)

_FLOW_SESSION_KEY = "oidc_flow"
_ACCOUNT_CHANGE_SESSION_KEY = "oidc_pending_account_change"
_ACCOUNT_CHANGE_TIMEOUT_SECONDS = 300

_IDP_CONFIG_CACHE_KEY = "oidc_idp_config"
_IDP_CONFIG_KEYS = [
    "issuer",
    "authorization_endpoint",
    "token_endpoint",
    "userinfo_endpoint",
]
_IDP_TIMEOUT_SECONDS = 10
_CLOCK_SKEW_SECONDS = 60

_RESULT_TEMPLATE = "account/oidc_result.html"

_ERROR_INVALID_REQUEST = _("This Switch edu-ID request is invalid.")
_ERROR_SESSION = _(
    "Your Switch edu-ID sign-in has expired or was already completed. Please try again."
)
_ERROR_IDP = _(
    "Something went wrong while communicating with Switch edu-ID. "
    "Please try again later."
)
_ERROR_MISSING_CLAIMS = _(
    "Switch edu-ID did not provide all the information we need. Please try again later."
)
_ERROR_WRONG_USER = _(
    "You are signed in to a different account than the one that started this "
    "request. Please try again."
)
_ERROR_NOT_LINKED = _(
    "This Switch edu-ID is not the one linked to your account. Please sign in to "
    "Switch edu-ID with the account you linked."
)
# Same msgid as allauth's account_inactive template, so its translations apply.
_ERROR_INACTIVE = _("This account is inactive.")
_ERROR_EMAIL_IN_USE = _(
    "An account with your email address already exists. Please sign in with your "
    "password (or reset it) and connect Switch edu-ID from your profile."
)
_ERROR_EMAIL_CONFLICT = _(
    "These email addresses of your Switch edu-ID belong to another account: "
    "%(emails)s. Each person can only have one account, so please remove them "
    "from the other account first, or contact us."
)


class _OidcError(Exception):
    """Ends the flow with an error page showing `message`.

    The exception's own text is logged, never shown to the user.
    """

    def __init__(self, status: int, message: str, log_message: str) -> None:
        super().__init__(log_message)
        self.status = status
        self.message = message


def _continue_url(request: HttpRequest) -> str:
    """Where to go after a result page: the profile, or back to sign-in."""
    return reverse("profile" if request.user.is_authenticated else "new_login")


def _render_result(
    request: HttpRequest, result: str, status: int = 200, **context
) -> HttpResponse:
    return render(
        request, _RESULT_TEMPLATE, {"result": result, **context}, status=status
    )


def _show_oidc_errors(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    @functools.wraps(view)
    def wrapper(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        try:
            return view(request, *args, **kwargs)
        except _OidcError as e:
            log.log(
                logging.ERROR if e.status >= 500 else logging.WARNING, "OIDC: %s", e
            )
            return _render_result(
                request,
                "error",
                status=e.status,
                error_message=e.message,
                continue_url=_continue_url(request),
            )

    return wrapper


#####################
# OIDC with the IdP #
#####################


def _idp_json(method: str, url: str, **kwargs) -> dict:
    """Make a request to Switch edu-ID and return its JSON object response."""
    try:
        response = requests.request(method, url, timeout=_IDP_TIMEOUT_SECONDS, **kwargs)
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.RequestException as e:
        body = e.response.text[:500] if e.response is not None else ""
        raise _OidcError(500, _ERROR_IDP, f"{method} {url} failed: {e} {body}") from e
    if not isinstance(data, dict):
        raise _OidcError(500, _ERROR_IDP, f"{method} {url}: response is not an object")
    return data


def _idp_config() -> dict:
    config = cache.get(_IDP_CONFIG_CACHE_KEY)
    if config is None:
        config = _idp_json("GET", settings.OIDC_IDP_CONFIGURATION)
        missing = [key for key in _IDP_CONFIG_KEYS if key not in config]
        if missing:
            raise _OidcError(500, _ERROR_IDP, f"IdP configuration lacks {missing}")
        cache.set(_IDP_CONFIG_CACHE_KEY, config, timeout=3600)
    return config


def _pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _id_token_claims(id_token: object, issuer: str, nonce: str) -> dict:
    """Check the ID token returned by the token endpoint and return its claims.

    The signature is not verified: the token comes straight from the token
    endpoint over TLS, which OIDC Core 3.1.3.7 accepts in place of it.
    """

    def rejected(reason: str) -> _OidcError:
        return _OidcError(500, _ERROR_IDP, f"ID token rejected: {reason}")

    if not isinstance(id_token, str):
        raise rejected("missing")
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError) as e:
        raise rejected(f"malformed: {e}") from e
    if not isinstance(claims, dict):
        raise rejected("malformed: payload is not an object")

    if claims.get("iss") != issuer:
        raise rejected(f"issuer {claims.get('iss')!r} is not {issuer!r}")
    audience = claims.get("aud")
    audiences = [audience] if isinstance(audience, str) else audience or []
    if settings.OIDC_CLIENT_ID not in audiences:
        raise rejected(f"audience {audience!r} does not contain our client")
    if len(audiences) > 1 and claims.get("azp") != settings.OIDC_CLIENT_ID:
        raise rejected(f"authorized party {claims.get('azp')!r} is not our client")
    expires = claims.get("exp")
    if not isinstance(expires, int | float):
        raise rejected("no expiry")
    if expires + _CLOCK_SKEW_SECONDS < time.time():
        raise rejected("expired")
    if claims.get("nonce") != nonce:
        raise rejected("nonce does not match")
    if not claims.get("sub"):
        raise rejected("no subject")
    return claims


def _fetch_claims(code: str, flow: dict) -> edu_id.EduIdClaims:
    """Exchange the authorization code for the user's claims."""
    idp_config = _idp_config()
    tokens = _idp_json(
        "POST",
        idp_config["token_endpoint"],
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.OIDC_REDIRECT_URI,
            "client_id": settings.OIDC_CLIENT_ID,
            "client_secret": settings.OIDC_CLIENT_SECRET,
            "code_verifier": flow["code_verifier"],
        },
    )
    if not tokens.get("access_token"):
        raise _OidcError(
            500, _ERROR_IDP, f"token response has no access_token: {sorted(tokens)}"
        )
    id_token_claims = _id_token_claims(
        tokens.get("id_token"), idp_config["issuer"], flow["nonce"]
    )

    userinfo = _idp_json(
        "GET",
        idp_config["userinfo_endpoint"],
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    # OIDC Core 5.3.2: the UserInfo sub must match the ID token sub.
    if userinfo.get("sub") != id_token_claims["sub"]:
        raise _OidcError(500, _ERROR_IDP, "userinfo sub does not match the ID token")
    try:
        return edu_id.EduIdClaims.from_userinfo(userinfo)
    except ValueError as e:
        raise _OidcError(500, _ERROR_MISSING_CLAIMS, f"userinfo: {e}") from e


#########
# Views #
#########


def _oidc_login_url(mode: Mode, next_url: str | None = None) -> str:
    params = {"mode": mode.value}
    if next_url:
        params["next"] = next_url
    return f"{reverse('oidc_login')}?{urlencode(params)}"


class EduIdLoginView(LoginView):
    """Sign-in page offering Switch edu-ID next to the password (staff pilot)."""

    template_name = "account/new_login.html"

    def get_context_data(self, **kwargs) -> dict:
        context = super().get_context_data(**kwargs)
        next_url = context.get("redirect_field_value")
        context["edu_id_login_url"] = _oidc_login_url(Mode.LOGIN, next_url)
        context["edu_id_signup_url"] = _oidc_login_url(Mode.SIGNUP, next_url)
        return context


@_show_oidc_errors
def oidc_login_view(request: HttpRequest) -> HttpResponse:
    """Start a flow: `mode` is a Mode, `next` where to go after signing in."""
    try:
        mode = Mode(request.GET.get("mode"))
    except ValueError:
        raise _OidcError(
            400, _ERROR_INVALID_REQUEST, f"unknown mode {request.GET.get('mode')!r}"
        ) from None

    next_url = request.GET.get("next")
    if next_url and not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        # request.is_secure() is always False behind our proxy (there is no
        # SECURE_PROXY_SSL_HEADER), but production only serves HTTPS.
        require_https=not settings.DEBUG,
    ):
        raise _OidcError(
            403, _ERROR_INVALID_REQUEST, f"next URL not allowed: {next_url!r}"
        )

    if mode in _SIGN_IN_MODES and request.user.is_authenticated:
        return HttpResponseRedirect(next_url or reverse("user_courses"))
    if mode in _ACCOUNT_MODES:
        if request.user.is_anonymous:
            return redirect_to_login(request.get_full_path())
        if mode == Mode.LINK and request.user.profile.has_edu_id():
            messages.warning(
                request,
                _("Switch edu-ID is already linked to your account."),
                extra_tags="alert-warning",
            )
            return HttpResponseRedirect(reverse("profile"))
        if mode == Mode.RENEW and not request.user.profile.has_edu_id():
            return HttpResponseRedirect(reverse("profile"))

    authorization_endpoint = _idp_config()["authorization_endpoint"]
    flow = {
        "mode": mode.value,
        "state": secrets.token_urlsafe(32),
        "nonce": secrets.token_urlsafe(32),
        "code_verifier": secrets.token_urlsafe(64),
        "next": next_url,
        # Account modes must come back to the account that started them.
        "user_id": request.user.id if mode in _ACCOUNT_MODES else None,
    }
    request.session[_FLOW_SESSION_KEY] = flow

    params = {
        "response_type": "code",
        "client_id": settings.OIDC_CLIENT_ID,
        "redirect_uri": settings.OIDC_REDIRECT_URI,
        "scope": settings.OIDC_SCOPES,
        "state": flow["state"],
        "nonce": flow["nonce"],
        "code_challenge": _pkce_challenge(flow["code_verifier"]),
        "code_challenge_method": "S256",
    }
    return HttpResponseRedirect(f"{authorization_endpoint}?{urlencode(params)}")


@_show_oidc_errors
def oidc_callback_view(request: HttpRequest) -> HttpResponse:
    """Where Switch edu-ID redirects back to; finishes the flow in the session."""
    flow = request.session.pop(_FLOW_SESSION_KEY, None)

    if request.GET.get("error"):
        log.info("OIDC: authorization ended with error: %s", request.GET.get("error"))
        messages.error(
            request,
            _("Switch edu-ID authentication was cancelled or failed."),
            extra_tags="alert-danger",
        )
        return HttpResponseRedirect(_continue_url(request))

    code = request.GET.get("code")
    if not flow or not code or request.GET.get("state") != flow["state"]:
        raise _OidcError(
            400,
            _ERROR_SESSION,
            f"callback rejected: flow={flow is not None} code={bool(code)} "
            f"state_match={bool(flow) and request.GET.get('state') == flow['state']}",
        )

    mode = Mode(flow["mode"])
    if mode in _SIGN_IN_MODES and request.user.is_authenticated:
        return HttpResponseRedirect(flow["next"] or reverse("user_courses"))
    if mode in _ACCOUNT_MODES and request.user.id != flow["user_id"]:
        raise _OidcError(
            403,
            _ERROR_WRONG_USER,
            f"{mode} rejected: signed in as user {request.user.id}, "
            f"flow started by user {flow['user_id']}",
        )

    claims = _fetch_claims(code, flow)

    if mode == Mode.LINK:
        return _link(request, claims)
    if mode == Mode.RENEW:
        return _renew(request, claims)
    return _sign_in(request, mode, claims, flow["next"])


def _link_edu_id(user: User, claims: edu_id.EduIdClaims, mode: Mode) -> SwitchData:
    try:
        return edu_id.link_edu_id(user, claims)
    except edu_id.EmailConflictError as e:
        raise _OidcError(
            409,
            _ERROR_EMAIL_CONFLICT % {"emails": ", ".join(e.emails)},
            f"{mode} rejected for user {user.pk}: {e}",
        ) from e


def _sign_in(
    request: HttpRequest, mode: Mode, claims: edu_id.EduIdClaims, next_url: str | None
) -> HttpResponse:
    try:
        user = edu_id.find_user(claims)
    except edu_id.AmbiguousAccountError as e:
        raise _OidcError(409, _ERROR_EMAIL_IN_USE, f"{mode} rejected: {e}") from e

    created = False
    if user is None:
        if mode == Mode.LOGIN:
            log.info("OIDC: login found no account for this edu-ID")
            link_url = _oidc_login_url(Mode.LINK)
            return _render_result(
                request,
                "no_account",
                login_url=f"{reverse('new_login')}?{urlencode({'next': link_url})}",
                signup_url=_oidc_login_url(Mode.SIGNUP, next_url),
            )
        user = edu_id.create_user(claims)
        created = True

    if not user.is_active:
        raise _OidcError(
            403, _ERROR_INACTIVE, f"{mode} rejected: user {user.pk} is inactive"
        )

    _link_edu_id(user, claims, mode)

    # allauth redirects to `redirect_url`, or returns its own response if the
    # login could not be completed.
    response = perform_login(
        request,
        user,
        email_verification="none",
        redirect_url=reverse("edit_profile")
        if created
        else next_url or reverse("user_courses"),
    )
    if request.user.is_authenticated:
        if created:
            request.session[PROFILE_REVIEW_SESSION_KEY] = True
        elif mode == Mode.SIGNUP:
            messages.info(
                request,
                _(
                    "You already have an account with this Switch edu-ID or "
                    "email address, so you have been signed in to it instead "
                    "of creating a new one."
                ),
                extra_tags="alert-info",
            )
    return response


def _link(request: HttpRequest, claims: edu_id.EduIdClaims) -> HttpResponse:
    existing = edu_id.find_switch_data(claims)
    if existing and existing.user_profile_id != request.user.profile.pk:
        # The edu-ID belongs to another account: ask before changing to it.
        other = existing.user_profile.user
        if not other.is_active:
            raise _OidcError(
                403,
                _ERROR_INACTIVE,
                f"link rejected: edu-ID belongs to inactive user {other.pk}",
            )
        request.session[_ACCOUNT_CHANGE_SESSION_KEY] = {
            "user_id": other.pk,
            "expires": time.time() + _ACCOUNT_CHANGE_TIMEOUT_SECONDS,
        }
        return _render_result(
            request,
            "confirm_change_account",
            other_account=other.email or other.username,
        )

    switch_data = _link_edu_id(request.user, claims, Mode.LINK)
    return _render_result(
        request,
        "linked",
        is_student=switch_data.is_student(),
        student_validity=request.user.profile.student_validity,
        continue_url=reverse("profile"),
    )


def _renew(request: HttpRequest, claims: edu_id.EduIdClaims) -> HttpResponse:
    existing = edu_id.find_switch_data(claims)
    if not existing or existing.user_profile_id != request.user.profile.pk:
        raise _OidcError(
            400,
            _ERROR_NOT_LINKED,
            f"renew rejected: edu-ID is not the one linked to user {request.user.id}",
        )
    switch_data = _link_edu_id(request.user, claims, Mode.RENEW)
    return _render_result(
        request,
        "renewed",
        is_student=switch_data.is_student(),
        student_validity=request.user.profile.student_validity,
        continue_url=reverse("profile"),
    )


@require_POST
@_show_oidc_errors
def oidc_change_account_view(request: HttpRequest) -> HttpResponse:
    """Sign in to the account an edu-ID is linked to, after the user confirmed it."""
    pending = request.session.pop(_ACCOUNT_CHANGE_SESSION_KEY, None)
    if not pending or pending["expires"] < time.time():
        raise _OidcError(
            400, _ERROR_SESSION, "account change rejected: none pending or expired"
        )

    user = User.objects.filter(pk=pending["user_id"], is_active=True).first()
    if user is None:
        raise _OidcError(
            403,
            _ERROR_INACTIVE,
            f"account change rejected: user {pending['user_id']} is missing or inactive",
        )

    logout(request)
    response = perform_login(request, user, email_verification="none")
    if not request.user.is_authenticated:
        return response
    return _render_result(request, "account_changed", continue_url=reverse("profile"))

"""Accounts and student status from Switch edu-ID claims.

The OIDC flow that obtains the claims is in tq_website/views/oidc.py.

Only email addresses that Switch edu-ID has verified are used: to find the
account of an edu-ID that is not linked yet, and to add them to the linked
account. An edu-ID is never linked while one of them belongs to another
account, so that each person keeps a single account.
"""

from dataclasses import dataclass

from allauth.account.adapter import get_adapter
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q

from courses.models import SwitchData

# https://help.switch.ch/eduid/federation/attributes/quality/
_VERIFIED_LEVEL = "https://eduid.ch/def/loa2"


class AmbiguousAccountError(Exception):
    """The edu-ID is not linked, and its email addresses do not identify exactly
    one account that has verified them."""


class EmailConflictError(Exception):
    """Some of the edu-ID's email addresses belong to other accounts."""

    def __init__(self, emails: list[str]) -> None:
        super().__init__(f"{len(emails)} email address(es) belong to other accounts")
        self.emails = emails


def _as_list(value: object) -> list[str]:
    """Switch edu-ID omits multi-valued claims without values, e.g. for users
    without a linked organisation."""
    if not value:
        return []
    return [value] if isinstance(value, str) else list(value)


@dataclass(frozen=True)
class EduIdClaims:
    """The claims of the Switch edu-ID userinfo endpoint that we use."""

    unique_id: str
    given_name: str
    family_name: str
    # Whether an organisation (e.g. a university) provided the name, rather
    # than the user typing it in.
    name_verified: bool
    email: str
    # Scoped affiliations, e.g. "student@ethz.ch".
    affiliations: list[str]
    # Lower case: the preferred address and the organisations' addresses.
    verified_emails: list[str]

    @classmethod
    def from_userinfo(cls, userinfo: dict) -> EduIdClaims:
        """Raises ValueError if required claims are missing or the email
        address is not verified."""
        required = ["swissEduPersonUniqueID", "given_name", "family_name", "email"]
        missing = [claim for claim in required if not userinfo.get(claim)]
        if missing:
            raise ValueError(f"missing claims {missing}")
        # Switch documents the preferred address as always verified.
        if userinfo.get("email_verified") is False:
            raise ValueError("email is not verified")

        email = userinfo["email"].lower()
        # Organisations provide their addresses themselves. Associated
        # addresses (swissEduIDAssociatedMail) are not used: Switch does not
        # document them as verified.
        verified_emails = {
            email,
            *(
                e.lower()
                for e in _as_list(userinfo.get("swissEduIDLinkedAffiliationMail"))
            ),
        }

        levels = set(_as_list(userinfo.get("swissEduIDAssuranceLevel")))
        name_levels = {f"givenName:{_VERIFIED_LEVEL}", f"surname:{_VERIFIED_LEVEL}"}

        return cls(
            unique_id=userinfo["swissEduPersonUniqueID"],
            given_name=userinfo["given_name"],
            family_name=userinfo["family_name"],
            name_verified=name_levels <= levels,
            email=email,
            affiliations=sorted(
                set(_as_list(userinfo.get("swissEduIDLinkedAffiliation")))
            ),
            verified_emails=sorted(verified_emails),
        )


def find_switch_data(claims: EduIdClaims) -> SwitchData | None:
    """The SwitchData of this edu-ID, if it is linked to an account."""
    return (
        SwitchData.objects.select_related("user_profile__user")
        .filter(swiss_edu_person_unique_id=claims.unique_id)
        .first()
    )


def _email_owners(emails: list[str]) -> list[tuple[str, int, bool]]:
    """(email, user id, verified) for each account that has one of the email
    addresses, verified or not, or as its User.email."""
    if not emails:
        return []
    query = Q()
    for email in emails:
        query |= Q(email__iexact=email)
    addresses = EmailAddress.objects.filter(query).values_list(
        "email", "user_id", "verified"
    )
    user_emails = User.objects.filter(query).values_list("email", "pk")
    return [
        (email.lower(), user_id, verified) for email, user_id, verified in addresses
    ] + [(email.lower(), user_id, False) for email, user_id in user_emails]


def find_user(claims: EduIdClaims) -> User | None:
    """The account linked to this edu-ID, else the one account that has one of
    its verified email addresses, verified on our side too.

    Raises AmbiguousAccountError if the email addresses belong to accounts, but
    not to exactly one that verified them.
    """
    switch_data = find_switch_data(claims)
    if switch_data:
        return switch_data.user_profile.user

    owners = _email_owners(claims.verified_emails)
    owner_ids = {user_id for _, user_id, _ in owners}
    if not owner_ids:
        return None
    if len(owner_ids) == 1 and any(verified for _, _, verified in owners):
        return User.objects.get(pk=owner_ids.pop())
    raise AmbiguousAccountError(
        f"the edu-ID's email addresses belong to {len(owner_ids)} account(s), "
        "not exactly one that verified them"
    )


@transaction.atomic
def create_user(claims: EduIdClaims) -> User:
    """Create an account from the edu-ID, without a password (one can be set later)."""
    user = User.objects.create_user(
        username=get_adapter().generate_unique_username(
            [claims.given_name, claims.family_name, claims.email, "user"]
        ),
        email=claims.email,
        first_name=claims.given_name,
        last_name=claims.family_name,
    )
    user.emailaddress_set.create(email=claims.email, verified=True, primary=True)
    # The post_save signal on User has already created the profile.
    return user


@transaction.atomic
def link_edu_id(user: User, claims: EduIdClaims) -> SwitchData:
    """Link the edu-ID to the user, or refresh the linked claims; add its
    verified email addresses to the account; and renew the student status if
    the edu-ID has a student affiliation.

    Raises EmailConflictError if verified addresses belong to other accounts.
    """
    conflicts = sorted(
        {
            email
            for email, user_id, _ in _email_owners(claims.verified_emails)
            if user_id != user.pk
        }
    )
    if conflicts:
        raise EmailConflictError(conflicts)

    switch_data, _ = SwitchData.objects.update_or_create(
        user_profile=user.profile,
        defaults={
            "swiss_edu_person_unique_id": claims.unique_id,
            "given_name": claims.given_name,
            "family_name": claims.family_name,
            "name_verified": claims.name_verified,
            "affiliations": claims.affiliations,
        },
    )

    # Addresses are only added or verified: the user manages the account's
    # addresses, and the primary one stays as it is.
    for email in claims.verified_emails:
        address = user.emailaddress_set.filter(email__iexact=email).first()
        if address is None:
            user.emailaddress_set.create(email=email, verified=True, primary=False)
        elif not address.verified:
            address.verified = True
            address.save(update_fields=["verified"])

    if switch_data.is_student():
        user.profile.renew_student_validity()
    return switch_data

import logging
from datetime import date, timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from post_office.models import EmailTemplate

from courses.models import StudentValidityGrant, UserProfile
from courses.models.user_profile import EDU_ID_RENEWAL_WINDOW
from email_system.services import send_all_emails

log = logging.getLogger("tq")


@transaction.atomic
def grant_student_validity(
    users: QuerySet[User], valid_until: date, motivation: str, issued_by: User
) -> int:
    """Set the student validity of users with a profile and log who did it and why."""
    profiles = UserProfile.objects.filter(user__in=users)
    StudentValidityGrant.objects.bulk_create(
        StudentValidityGrant(
            user_id=profile.user_id,
            valid_until=valid_until,
            motivation=motivation,
            issued_by=issued_by,
        )
        for profile in profiles
    )
    return profiles.update(student_validity=valid_until)


def send_student_status_expiring_emails() -> None:
    """Remind users whose student status can now be renewed to renew it."""
    _send_student_status_emails(
        template_name="student_status_expiring",
        student_validity=timezone.localdate() + EDU_ID_RENEWAL_WINDOW,
    )


def send_student_status_expired_emails() -> None:
    """Tell users whose student status expired yesterday that they can renew it."""
    _send_student_status_emails(
        template_name="student_status_expired",
        student_validity=timezone.localdate() - timedelta(days=1),
    )


def _send_student_status_emails(template_name: str, student_validity: date) -> None:
    try:
        email_template = EmailTemplate.objects.get(name=template_name)
    except EmailTemplate.DoesNotExist:
        log.error("EmailTemplate '%s' not found; aborting send", template_name)
        return

    # Only the Switch edu-ID student status uses student_validity, and it can only be
    # renewed with a linked edu-ID.
    profiles = UserProfile.objects.filter(
        student_validity=student_validity,
        switch_data__isnull=False,
        user__is_active=True,
        # Same condition as UserProfile.uses_edu_id_student_status (staff pilot).
        user__is_staff=True,
    ).select_related("user")

    with override("de"):
        profile_url_de = f"https://{settings.DEPLOYMENT_DOMAIN}{reverse('profile')}"
    with override("en"):
        profile_url_en = f"https://{settings.DEPLOYMENT_DOMAIN}{reverse('profile')}"

    emails = [
        {
            "to": profile.user.email,
            "reply_to": settings.EMAIL_ADDRESS_COURSE_SUBSCRIPTIONS,
            "template": email_template,
            "context": {
                "first_name": profile.user.first_name,
                "valid_until": student_validity.strftime("%d.%m.%Y"),
                "profile_url_de": profile_url_de,
                "profile_url_en": profile_url_en,
            },
        }
        for profile in profiles
        if profile.user.email
    ]

    log.info("Sending %d '%s' emails", len(emails), template_name)
    if emails:
        send_all_emails(emails)

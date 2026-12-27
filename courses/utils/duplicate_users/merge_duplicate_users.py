import logging
from typing import Any

from django.contrib.auth.models import User
from django.db import transaction

log = logging.getLogger("merge_duplicate_users")


@transaction.atomic
def merge_duplicate_users(to_merge) -> None:
    from courses.models import UserProfile

    for primary, aliases in to_merge.items():
        user: User = User.objects.get(id=primary)
        user_aliases: list[User] = list(User.objects.filter(id__in=aliases))
        user.date_joined = (
            User.objects.filter(id__in=aliases)
            .order_by("date_joined")
            .first()
            .date_joined
        )
        user.save()

        log.info(f"Merging {user}")

        profile = user.profile
        profile.legi = _get_value_from_most_recent_alias_profile(
            aliases, profile, "legi"
        )
        profile.address = _get_value_from_most_recent_alias_profile(
            aliases, profile, "address"
        )
        profile.phone_number = _get_value_from_most_recent_alias_profile(
            aliases, profile, "phone_number"
        )
        profile.student_status = _get_value_from_most_recent_alias_profile(
            aliases, profile, "student_status"
        )
        profile.body_height = _get_value_from_most_recent_alias_profile(
            aliases, profile, "body_height"
        )
        profile.about_me = _get_value_from_most_recent_alias_profile(
            aliases, profile, "about_me"
        )
        profile.birthdate = _get_value_from_most_recent_alias_profile(
            aliases, profile, "birthdate"
        )
        profile.nationality = _get_value_from_most_recent_alias_profile(
            aliases, profile, "nationality"
        )
        profile.residence_permit = _get_value_from_most_recent_alias_profile(
            aliases, profile, "residence_permit"
        )
        profile.ahv_number = _get_value_from_most_recent_alias_profile(
            aliases, profile, "ahv_number"
        )
        profile.zemis_number = _get_value_from_most_recent_alias_profile(
            aliases, profile, "zemis_number"
        )
        profile.fixed_hourly_wage = _get_value_from_most_recent_alias_profile(
            aliases, profile, "fixed_hourly_wage"
        )
        profile.save()

        bank_account = _get_value_from_most_recent_alias_profile(
            aliases, profile, "bank_account"
        )
        if bank_account:
            bank_account.user_profile = profile
            bank_account.save()

        for alias in user_aliases:
            try:
                profile = alias.profile
                profile.delete()
            except UserProfile.DoesNotExist:
                pass

            for subscription in alias.subscriptions.all():
                subscription.user = user
                subscription.save()

            for subscription in alias.subscriptions_as_partner.all():
                subscription.partner = user
                subscription.save()

            for event_registration in alias.event_registrations.all():
                event_registration.user = user
                event_registration.save()

            for survey_instance in alias.survey_instances.all():
                survey_instance.user = user
                survey_instance.save()

            for teaching in alias.teaching_courses.all():
                teaching.teacher = user
                teaching.save()

            for function in alias.functions.all():
                function.users.remove(alias)
                function.users.add(user)
                function.save()

            _move_history(alias, user)

            alias.delete()


def _move_history(alias: User, user: User) -> None:
    """Move what deleting the alias would erase, or what would forbid deleting it."""
    from courses.models import (
        Attendance,
        LessonOccurrenceTeach,
        RoomAccessCodeView,
        StudentValidityGrant,
        Voucher,
    )

    # one record per lesson: where both accounts have one, the primary's is kept
    for model, owner in ((LessonOccurrenceTeach, "teacher"), (Attendance, "user")):
        taken = model.objects.filter(**{owner: user}).values("lesson_occurrence")
        model.objects.filter(**{owner: alias}).exclude(
            lesson_occurrence__in=taken
        ).update(**{owner: user})

    Voucher.objects.filter(sent_to=alias).update(sent_to=user)
    RoomAccessCodeView.objects.filter(user=alias).update(user=user)
    StudentValidityGrant.objects.filter(user=alias).update(user=user)
    for event in alias.resposible_for_events.all():
        event.responsible.add(user)


def _get_value_from_most_recent_alias_profile(alias_ids, profile, field) -> Any | None:
    from courses.models import UserProfile

    value = getattr(profile, field)
    if value:
        return value

    for user in User.objects.filter(id__in=alias_ids).order_by("-last_login"):
        try:
            profile = user.profile
            value = getattr(profile, field)
            if value:
                return value
        except UserProfile.DoesNotExist:
            pass

    return None

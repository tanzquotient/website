"""Membership rules of the "Active teachers" group.

Teaching currently always makes a user a member. Members (including manually
added ones) stay until they have not logged in for a year. Logging in alone
never adds anyone. A manual removal is not remembered: whoever teaches is added
again.
"""

from datetime import datetime, timedelta

from django.contrib.auth.models import Group, User
from django.db import transaction
from django.utils import timezone

from courses.models import Teach

from ..definitions import GroupDefinitions
from ..models import ActiveTeacher

INACTIVITY_LIMIT = timedelta(days=365)


def _get_group() -> Group:
    group, _ = Group.objects.get_or_create(name=GroupDefinitions.ACTIVE_TEACHERS.name)
    return group


def _current_teacher_ids() -> set[int]:
    teachers = (
        User.objects.filter(
            is_active=True, teaching_courses__isnull=False, profile__isnull=False
        )
        .select_related("profile")
        .distinct()
    )
    return {user.id for user in teachers if user.profile.is_current_teacher()}


def _last_activity(member: ActiveTeacher) -> datetime:
    last_activity = member.user.last_login or member.user.date_joined
    if member.manually_added_at is None:
        return last_activity
    return max(last_activity, member.manually_added_at)


@transaction.atomic
def sync_active_teachers() -> None:
    cutoff = timezone.now() - INACTIVITY_LIMIT
    current_ids = _current_teacher_ids()

    expired_ids = [
        member.pk
        for member in ActiveTeacher.objects.select_related("user")
        if not member.user.is_active
        or (member.user_id not in current_ids and _last_activity(member) < cutoff)
    ]
    ActiveTeacher.objects.filter(pk__in=expired_ids).delete()

    member_ids = set(ActiveTeacher.objects.values_list("user_id", flat=True))
    ActiveTeacher.objects.bulk_create(
        [ActiveTeacher(user_id=user_id) for user_id in current_ids - member_ids]
    )

    _get_group().user_set.set(member_ids | current_ids)


@transaction.atomic
def add_manually(member: ActiveTeacher, added_by: User) -> None:
    member.manually_added_at = timezone.now()
    member.manually_added_by = added_by
    member.save()
    _get_group().user_set.add(member.user)


@transaction.atomic
def remove_members(members) -> list[User]:
    """Removes the members and returns those who will be added again."""
    users = [member.user for member in members.select_related("user")]
    ActiveTeacher.objects.filter(user__in=users).delete()
    _get_group().user_set.remove(*users)

    current_ids = _current_teacher_ids()
    return [user for user in users if user.id in current_ids]


@transaction.atomic
def seed_active_teachers() -> None:
    """Initial filling of the group: also considers recent teachers.

    Adds everyone who taught and logged in during the past year, on top of the
    current teachers.
    """
    today = timezone.localdate()
    since = today - INACTIVITY_LIMIT
    teachings = (
        Teach.objects.filter(
            teacher__is_active=True,
            teacher__last_login__gte=timezone.now() - INACTIVITY_LIMIT,
        )
        .select_related("course__period", "course__offering__period")
        .prefetch_related("course__lesson_occurrences")
    )
    recent_ids = {
        teaching.teacher_id
        for teaching in teachings
        if not teaching.course.cancelled
        and since <= teaching.course.get_last_lesson_date() <= today
    }
    member_ids = set(ActiveTeacher.objects.values_list("user_id", flat=True))
    ActiveTeacher.objects.bulk_create(
        [ActiveTeacher(user_id=user_id) for user_id in recent_ids - member_ids]
    )
    sync_active_teachers()

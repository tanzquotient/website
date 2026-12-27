from collections.abc import Iterable

from django.contrib.auth.models import AnonymousUser, User
from django.db.models import prefetch_related_objects

from courses.models import Course


def get_recommended_courses(
    user: User | AnonymousUser, courses: Iterable[Course]
) -> tuple[list[Course], list[Course]]:
    """
    Returns the courses which are open for signup and recommended to the user
    based on their courses, in two lists:

    - follow-ups, as defined by the predecessors of the course type
    - companions, as defined by the recommendations of the course type
    """
    if not user.is_authenticated:
        return [], []

    subscriptions = list(
        user.subscriptions.select_related(
            "course__offering__period", "course__period"
        ).prefetch_related("course__lesson_occurrences")
    )
    attended = [s.course for s in subscriptions if s.is_accepted()]
    if not attended:
        return [], []

    attended_type_ids = {course.type_id for course in attended}
    subscribed_course_ids = {s.course_id for s in subscriptions}
    # Signing up for one of the parallel courses of a type settles the type
    subscribed_types_per_offering = {
        (s.course.offering_id, s.course.type_id) for s in subscriptions if s.is_active()
    }

    candidates = [
        course
        for course in courses
        if course.display
        and not course.cancelled
        and course.is_regular()
        and (course.is_subscription_allowed() or course.opens_soon)
        and not course.is_over()
        and course.id not in subscribed_course_ids
    ]
    prefetch_related_objects(
        [c.type for c in candidates], "predecessors", "recommendations"
    )

    def is_follow_up(course: Course) -> bool:
        if (course.offering_id, course.type_id) in subscribed_types_per_offering:
            return False

        predecessor_ids = {t.id for t in course.type.predecessors.all()}
        # Only repeat a course type if it is meant to be taken repeatedly
        if (
            course.type_id in attended_type_ids
            and course.type_id not in predecessor_ids
        ):
            return False

        return any(
            previous.type_id in predecessor_ids and course.follows_recently(previous)
            for previous in attended
        )

    def is_companion(course: Course) -> bool:
        return any(
            previous.type_id == recommendation.participant_of_id
            and (
                course.follows_recently(previous)
                if recommendation.requires_completion
                else course.accompanies_or_follows_recently(previous)
            )
            for recommendation in course.type.recommendations.all()
            for previous in attended
        )

    follow_ups = [course for course in candidates if is_follow_up(course)]
    companions = [
        course
        for course in candidates
        if course not in follow_ups and is_companion(course)
    ]
    return follow_ups, companions


def recommended_section(
    user: User | AnonymousUser, sections: Iterable[dict]
) -> dict[str, list[Course]]:
    courses = [course for section in sections for course in section["courses"]]
    follow_ups, companions = get_recommended_courses(user, courses)
    # Set on the course itself to be highlighted wherever it is listed
    for course in follow_ups + companions:
        course.is_recommended = True

    # Companions like trainings have a course per session, only the next one is shown
    next_of_type = {}
    for course in sorted(companions, key=Course.get_first_lesson_date):
        next_of_type.setdefault(course.type_id, course)

    shown = follow_ups + list(next_of_type.values())
    return {"courses": [course for course in courses if course in shown]}

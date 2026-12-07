from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from courses.models import (
    Course,
    CourseSubscriptionType,
    LessonOccurrence,
    LessonOccurrenceTeach,
)
from utils.tables.cell import Cell


def get_teachers_overview_data(use_html: bool = False) -> list[list]:
    lesson_occurrences = (
        LessonOccurrence.objects.prefetch_related("teachers", "course")
        .exclude(course__cancelled=True)
        .order_by("start")
        .all()
    )
    years = range(
        lesson_occurrences.first().start.year,
        lesson_occurrences.last().start.year + 1,
    )
    header = (
        [_("First name"), _("Last name")]
        + list(years)
        + [_("Total years"), _("Total hours")]
    )
    teachers_data = {}
    for l in lesson_occurrences:
        if l.course.is_external():
            continue
        for t in l.teachers.all():
            teachers_data.setdefault(
                t,
                {y: Decimal(0) for y in years},
            )
            teachers_data[t][l.start.year] += l.get_hours()

    rows = []
    for t, t_data in teachers_data.items():
        first_name = t.first_name
        last_name = t.last_name
        if use_html:
            teacher_url = reverse(
                "courses:teacher_lessons", kwargs={"teacher_id": t.pk}
            )
            first_name = format_html('<a href="{}">{}</a>', teacher_url, first_name)
            last_name = format_html('<a href="{}">{}</a>', teacher_url, last_name)
        rows.append(
            [first_name, last_name]
            + [round(t_data[y], 2) or Cell("-", 0) for y in years]
            + [
                len(years) - list(t_data.values()).count(Decimal(0)),
                round(sum(t_data.values(), Decimal(0)), 2),
            ]
        )

    sorted_rows = sorted(rows, key=lambda r: r[-1], reverse=True)
    return [header] + sorted_rows


def get_teacher_lessons_data(
    teacher: User, use_html: bool = False, link_courses: bool = False
) -> list[list]:
    lesson_teaches = (
        LessonOccurrenceTeach.objects.filter(
            teacher=teacher,
            lesson_occurrence__end__lte=timezone.now(),
        )
        .exclude(lesson_occurrence__course__cancelled=True)
        .exclude(
            lesson_occurrence__course__subscription_type=CourseSubscriptionType.EXTERNAL
        )
        .select_related("lesson_occurrence__course")
        .order_by("-lesson_occurrence__start", "-pk")
    )

    rows = [[_("Date"), _("Course"), _("Duration"), _("Salary per lesson")]]
    total_hours = Decimal(0)
    total_wage = Decimal(0)
    for lesson_teach in lesson_teaches:
        occurrence = lesson_teach.lesson_occurrence
        hours = occurrence.get_hours()
        # round per lesson so the total matches the sum of the displayed rows
        wage = lesson_teach.get_wage().quantize(Decimal("0.01"))
        total_hours += hours
        total_wage += wage
        rows.append(
            [
                Cell(_format_lesson_time(occurrence, use_html), occurrence.start),
                _format_course(occurrence.course, use_html and link_courses),
                Cell(_format_hours(hours), hours),
                Cell(f"{wage:.2f} CHF", wage),
            ]
        )

    num_lessons = len(rows) - 1
    if num_lessons:
        rows.append(
            [
                _("Total"),
                _("Lessons: %(count)d") % {"count": num_lessons},
                _format_hours(total_hours),
                f"{total_wage:.2f} CHF",
            ]
        )

    return rows


def _format_course(course: Course, link: bool) -> str:
    if not link:
        return course.name
    # cancelled courses have no presence page, but they are excluded above
    url = reverse("payment:course_teacher_presence", kwargs={"course": course.pk})
    return format_html('<a href="{}">{}</a>', url, course.name)


def _format_lesson_time(occurrence: LessonOccurrence, use_html: bool) -> str:
    # DB values are UTC: show them in the website's time zone
    start = timezone.localtime(occurrence.start)
    if not use_html:
        # compact, so spreadsheet programs can parse it
        return date_format(start, "SHORT_DATETIME_FORMAT")
    # the website's standard date format, with the lesson's time range
    end = timezone.localtime(occurrence.end)
    return (
        f"{date_format(start)}, {date_format(start, 'H:i')} – {date_format(end, 'H:i')}"
    )


def _format_hours(hours: Decimal) -> str:
    # get_hours() builds a Decimal from a float, so round before printing
    return f"{hours:.2f}".rstrip("0").rstrip(".") + " h"

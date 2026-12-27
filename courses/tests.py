from datetime import date, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.contrib.auth.signals import user_logged_in
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone, translation

from courses.models import (
    Course,
    CourseSubscriptionType,
    CourseType,
    LessonOccurrence,
    LessonOccurrenceTeach,
    Offering,
    Period,
    Style,
    UserProfile,
)
from courses.services.data.teachers_overview import (
    get_teacher_lessons_data,
    get_teachers_overview_data,
)
from groups.definitions import GroupDefinitions
from groups.services import update_groups
from utils.export import export_csv
from utils.tables.cell import Cell


class DataFill(TestCase):
    def setUp(self):
        s = Style(name="Social 1")
        s.save()

    def test_something(self):
        pass


class TeacherLessonsTests(TestCase):
    def setUp(self):
        # force_login sends user_logged_in with a bare HttpRequest that has no
        # LANGUAGE_CODE, which UserProfile.set_language expects
        user_logged_in.disconnect(UserProfile.set_language)
        self.addCleanup(user_logged_in.connect, UserProfile.set_language)
        self.teacher = User.objects.create_user(
            username="teacher",
            first_name="Dance",
            last_name="Teacher",
            is_staff=True,
        )
        period = Period.objects.create(
            date_from=timezone.localdate() - timedelta(days=30),
            date_to=timezone.localdate(),
        )
        offering = Offering.objects.create(name="Test offering", period=period)
        course_type = CourseType.objects.create()
        course_type.set_current_language("en")
        course_type.title = "Test course"
        course_type.save()
        self.course = Course.objects.create(
            name="Test course",
            offering=offering,
            type=course_type,
            subscription_type=CourseSubscriptionType.REGULAR,
        )
        now = timezone.now()
        self.lesson = LessonOccurrence.objects.create(
            course=self.course,
            start=now - timedelta(hours=3),
            end=now - timedelta(hours=1),
        )
        LessonOccurrenceTeach.objects.create(
            lesson_occurrence=self.lesson,
            teacher=self.teacher,
            hourly_wage=Decimal("35.00"),
        )
        self.teacher.user_permissions.add(
            Permission.objects.get(codename="view_finance_data")
        )

    def test_finance_data_permission_shows_teacher_lesson_pay(self):
        self.client.force_login(self.teacher)
        response = self.client.get(
            reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test course")
        self.assertContains(response, "2 h")
        self.assertContains(response, "70.00 CHF")

    def test_staff_cannot_view_teacher_lesson_pay(self):
        self.teacher.user_permissions.clear()
        self.client.force_login(self.teacher)

        response = self.client.get(
            reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk})
        )

        self.assertEqual(response.status_code, 403)

    def test_teacher_lesson_pages_redirect_anonymous_users_to_login(self):
        url = reverse("courses:teachers_overview")

        response = self.client.get(url)

        self.assertRedirects(
            response, f"{settings.LOGIN_URL}?next={url}", fetch_redirect_response=False
        )

    def test_overview_requires_permission(self):
        user = User.objects.create_user(username="someone", email="someone@example.com")
        self.client.force_login(user)

        response = self.client.get(reverse("courses:teachers_overview"))

        self.assertEqual(response.status_code, 403)

    def test_finance_group_can_read_teacher_salaries(self):
        update_groups()
        group = Group.objects.get(name=GroupDefinitions.VSETH_FINANCE.name)
        group.permissions.add(
            Permission.objects.get(
                codename="view_teacher_salaries", content_type__app_label="courses"
            )
        )
        finance = User.objects.create_user(
            username="finance", email="finance@example.com"
        )
        finance.groups.add(group)
        self.client.force_login(finance)
        lessons_url = reverse(
            "courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk}
        )
        overview_url = reverse("courses:teachers_overview")

        for url in (overview_url, lessons_url):
            for params in ({}, {"format": "csv"}, {"format": "excel"}):
                with self.subTest(url=url, params=params):
                    self.assertEqual(self.client.get(url, params).status_code, 200)
        # no link to the teacher presence page, which finance can't open
        response = self.client.get(lessons_url)
        self.assertContains(response, "Test course")
        self.assertNotContains(response, "teacher-presence")
        # menu entry
        self.assertContains(self.client.get(reverse("user_courses")), overview_url)
        # but nothing else for staff
        self.assertNotEqual(self.client.get(reverse("admin:index")).status_code, 200)
        self.assertNotEqual(
            self.client.get(reverse("courses:subscription_overview")).status_code, 200
        )

    def test_staff_get_links_to_teacher_presence(self):
        self.client.force_login(self.teacher)

        response = self.client.get(
            reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk})
        )

        self.assertContains(
            response,
            reverse(
                "payment:course_teacher_presence", kwargs={"course": self.course.pk}
            ),
        )

    def test_teacher_overview_links_to_lesson_details(self):
        data = get_teachers_overview_data(use_html=True)

        self.assertIn(
            reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk}),
            str(data[1][0]),
        )

    def test_teacher_lesson_data_uses_recorded_wage_and_hours(self):
        data = get_teacher_lessons_data(self.teacher)

        self.assertEqual(data[1][2:], ["2 h", "70.00 CHF"])
        self.assertEqual(data[-1][2:], ["2 h", "70.00 CHF"])

    def test_teacher_lesson_data_excludes_upcoming_lessons(self):
        now = timezone.now()
        upcoming_lesson = LessonOccurrence.objects.create(
            course=self.course,
            start=now + timedelta(hours=1),
            end=now + timedelta(hours=2),
        )
        LessonOccurrenceTeach.objects.create(
            lesson_occurrence=upcoming_lesson,
            teacher=self.teacher,
            hourly_wage=Decimal("35.00"),
        )

        data = get_teacher_lessons_data(self.teacher)

        # header, one past lesson, totals row
        self.assertEqual(len(data), 3)

    def test_teacher_lesson_data_formats_fractional_hours(self):
        self.lesson.end = self.lesson.start + timedelta(minutes=80)
        self.lesson.save()

        data = get_teacher_lessons_data(self.teacher)

        self.assertEqual(data[1][2:], ["1.33 h", "46.55 CHF"])

    def test_teacher_lesson_data_totals_row(self):
        second_lesson = LessonOccurrence.objects.create(
            course=self.course,
            start=self.lesson.start - timedelta(days=7),
            end=self.lesson.start - timedelta(days=7) + timedelta(minutes=80),
        )
        LessonOccurrenceTeach.objects.create(
            lesson_occurrence=second_lesson,
            teacher=self.teacher,
            hourly_wage=Decimal("35.00"),
        )

        with translation.override("en"):
            data = get_teacher_lessons_data(self.teacher)

        lesson_rows, totals = data[1:-1], data[-1]
        self.assertEqual(len(lesson_rows), 2)
        self.assertEqual(totals[:3], ["Total", "Lessons: 2", "3.33 h"])
        # the total is the sum of the displayed (rounded) wages
        displayed_sum = sum(Decimal(row[3].removesuffix(" CHF")) for row in lesson_rows)
        self.assertEqual(totals[3], f"{displayed_sum:.2f} CHF")

    def test_teacher_lesson_data_without_lessons_has_no_totals_row(self):
        LessonOccurrenceTeach.objects.all().delete()

        self.assertEqual(len(get_teacher_lessons_data(self.teacher)), 1)

    def test_teacher_lessons_export(self):
        self.client.force_login(self.teacher)
        url = reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk})

        csv_response = self.client.get(url, {"format": "csv"})
        excel_response = self.client.get(url, {"format": "excel"})

        self.assertEqual(csv_response.status_code, 200)
        self.assertIn("70.00 CHF", csv_response.content.decode())
        self.assertNotIn(b"<html", csv_response.content)
        self.assertEqual(excel_response.status_code, 200)
        self.assertIn("spreadsheetml", excel_response["Content-Type"])

    def test_teacher_lessons_page_has_download_button(self):
        self.client.force_login(self.teacher)
        url = reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk})

        response = self.client.get(url)

        self.assertContains(response, f"{url}?format=excel")

    def test_teacher_lessons_page_is_sortable_with_totals_in_footer(self):
        LessonOccurrenceTeach.objects.create(
            lesson_occurrence=LessonOccurrence.objects.create(
                course=self.course,
                start=self.lesson.start - timedelta(days=7),
                end=self.lesson.end - timedelta(days=7),
            ),
            teacher=self.teacher,
            hourly_wage=Decimal("35.00"),
        )
        self.client.force_login(self.teacher)

        response = self.client.get(
            reverse("courses:teacher_lessons", kwargs={"teacher_id": self.teacher.pk})
        )

        self.assertContains(response, 'class="table table-hover table-striped')
        self.assertContains(response, "sortable asc")
        self.assertContains(
            response, f'data-sort="{int(self.lesson.start.timestamp())}"'
        )
        self.assertContains(response, '<tfoot class="fw-bold">')
        self.assertContains(response, "data-label-min=")
        local_day = timezone.localtime(self.lesson.start).date().isoformat()
        self.assertContains(response, f'data-date="{local_day}"')
        # from basis_tables.html
        self.assertContains(response, "sortable-base.min.css", count=1)
        self.assertContains(response, "sortable.min.js", count=1)
        self.assertContains(response, "js/tables.js", count=1)

    def test_teacher_lesson_dates_use_local_time(self):
        start = timezone.make_aware(datetime(2026, 1, 12, 19, 0))  # Europe/Zurich
        self.lesson.start = start
        self.lesson.end = start + timedelta(minutes=75)
        self.lesson.save()

        with translation.override("de"):
            html_data = get_teacher_lessons_data(self.teacher, use_html=True)
            export_data = get_teacher_lessons_data(self.teacher)

        # website's standard date format, with the lesson's time range
        self.assertEqual(html_data[1][0], "Montag, 12. Januar 2026, 19:00 – 20:15")
        # compact for spreadsheets
        self.assertEqual(export_data[1][0], "12.01.2026 19:00")
        self.assertEqual(html_data[1][0].sort_key, start)

    def test_teacher_lesson_course_links_to_teacher_presence(self):
        url = reverse(
            "payment:course_teacher_presence", kwargs={"course": self.course.pk}
        )

        html_data = get_teacher_lessons_data(
            self.teacher, use_html=True, link_courses=True
        )
        unlinked_data = get_teacher_lessons_data(self.teacher, use_html=True)
        export_data = get_teacher_lessons_data(self.teacher, link_courses=True)

        self.assertEqual(html_data[1][1], f'<a href="{url}">Test course</a>')
        self.assertEqual(unlinked_data[1][1], "Test course")
        self.assertEqual(export_data[1][1], "Test course")


class TableTests(SimpleTestCase):
    def render(self, data, footer=0):
        template = Template("{% load tq_tags %}{% table data footer=footer %}")
        with translation.override("de"):
            return template.render(Context({"data": data, "footer": footer}))

    def test_cell_is_exported_as_its_display_text(self):
        cell = Cell("9.50 CHF", Decimal("9.50"))

        response = export_csv("test", [["Salary"], [cell]])

        self.assertEqual(cell.sort_key, Decimal("9.50"))
        self.assertEqual(response.content.decode().splitlines(), ["Salary", "9.50 CHF"])

    def test_sort_keys_are_not_localized(self):
        html = self.render(
            [
                ["Name", "Salary"],
                ["A", Cell("9.50 CHF", Decimal("9.50"))],
                ["B", "x"],
            ]
        )

        # a Decimal would render as "9,50" in German, which sorts as text
        self.assertIn('data-sort="9.50"', html)
        self.assertEqual(html.count("data-sort="), 1)

    def test_date_cells_sort_by_timestamp_and_filter_by_local_date(self):
        start = timezone.make_aware(datetime(2026, 1, 12, 0, 30))  # Europe/Zurich
        html = self.render(
            [
                ["Date"],
                [Cell("12.01.2026", start)],
                [Cell("1.1.2026", date(2026, 1, 1))],
            ]
        )

        self.assertIn(f'data-sort="{int(start.timestamp())}"', html)
        # 23:30 UTC on Jan 11, but the lesson is on Jan 12 locally
        self.assertIn('data-date="2026-01-12"', html)
        self.assertIn(f'data-sort="{date(2026, 1, 1).toordinal()}"', html)
        self.assertIn('data-date="2026-01-01"', html)

    def test_footer_rows_are_rendered_in_tfoot(self):
        html = self.render([["Name"], ["A"], ["B"], ["Total"]], footer=1)

        tbody, tfoot = html.split("<tfoot")
        self.assertNotIn("Total", tbody)
        self.assertIn("Total", tfoot)
        self.assertIn("data-table-filter-hint", html)

    def test_single_row_table_is_not_interactive(self):
        html = self.render([["Note"], ["Some courses are not completed yet."]])

        self.assertNotIn("sortable", html)
        self.assertNotIn("data-table-filter", html)

    def test_table_without_body_rows_still_shows_footer(self):
        html = self.render([["Course"], ["TOTAL"]], footer=1)

        self.assertIn("<tfoot", html)
        self.assertIn("TOTAL", html)

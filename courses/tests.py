from datetime import date, datetime, timedelta
from decimal import Decimal

from cms.api import add_plugin
from cms.models import Placeholder
from cms.plugin_rendering import ContentRenderer
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, Group, Permission, User
from django.contrib.auth.signals import user_logged_in
from django.core.cache import cache
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone, translation
from sekizai.context import SekizaiContext

from courses.models import (
    Course,
    CourseSubscriptionType,
    CourseType,
    CourseTypeRecommendation,
    LessonOccurrence,
    LessonOccurrenceTeach,
    Offering,
    Period,
    Style,
    Subscribe,
    SubscribeState,
    UserProfile,
)
from courses.services.data.teachers_overview import (
    get_teacher_lessons_data,
    get_teachers_overview_data,
)
from courses.services.recommendations import (
    get_recommended_courses,
    recommended_section,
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


class RecommendedCoursesTests(TestCase):
    def setUp(self):
        # The course list is cached across tests
        cache.clear()
        self.user = User.objects.create_user(username="dancer")
        self.today = timezone.localdate()
        self.past_offering = self.create_offering("Past", start_in_days=-90)
        self.offering = self.create_offering("Next", start_in_days=14, active=True)
        self.salsa3 = self.create_type("Salsa 3")
        self.salsa4 = self.create_type("Salsa 4", predecessors=[self.salsa3])
        self.attended = self.subscribe(
            self.create_course(self.past_offering, self.salsa3)
        )
        self.course = self.create_course(self.offering, self.salsa4)

    def create_offering(self, name, start_in_days, **kwargs):
        start = self.today + timedelta(days=start_in_days)
        period = Period.objects.create(
            date_from=start, date_to=start + timedelta(days=60)
        )
        return Offering.objects.create(name=name, period=period, display=True, **kwargs)

    def create_type(self, title, predecessors=()):
        course_type = CourseType.objects.create()
        course_type.set_current_language("en")
        course_type.title = title
        course_type.save()
        course_type.predecessors.set(predecessors)
        return course_type

    def create_course(self, offering, course_type):
        return Course.objects.create(name="Course", offering=offering, type=course_type)

    def subscribe(self, course, state=SubscribeState.COMPLETED):
        return Subscribe.objects.create(user=self.user, course=course, state=state)

    def recommended(self):
        follow_ups, companions = get_recommended_courses(
            self.user, Course.objects.all()
        )
        return follow_ups + companions

    def test_successor_of_recent_course_is_recommended(self):
        self.assertEqual(self.recommended(), [self.course])

    def test_nothing_recommended_to_anonymous_users(self):
        self.assertEqual(
            get_recommended_courses(AnonymousUser(), Course.objects.all()), ([], [])
        )

    def test_rejected_predecessor_does_not_count(self):
        self.attended.state = SubscribeState.REJECTED
        self.attended.save()

        self.assertEqual(self.recommended(), [])

    def test_predecessor_taken_too_long_ago_does_not_count(self):
        self.offering.early_signup_max_days = 10
        self.offering.save()

        self.assertEqual(self.recommended(), [])
        self.assertFalse(self.course.is_user_eligible_for_early_signup(self.user))

    def test_concurrent_predecessor_does_not_count(self):
        self.attended.course.offering = self.offering
        self.attended.course.save()
        self.attended.state = SubscribeState.CONFIRMED
        self.attended.save()

        self.assertEqual(self.recommended(), [])
        self.assertFalse(self.course.is_user_eligible_for_early_signup(self.user))

    def test_recent_predecessor_allows_early_signup(self):
        self.assertTrue(self.course.is_user_eligible_for_early_signup(self.user))

    def test_closed_course_is_not_recommended(self):
        self.offering.active = False
        self.offering.save()

        self.assertEqual(self.recommended(), [])

    def test_signing_up_settles_parallel_courses_of_the_type(self):
        self.create_course(self.offering, self.salsa4)
        self.subscribe(self.course, SubscribeState.NEW)

        self.assertEqual(self.recommended(), [])

    def test_attended_type_is_only_repeated_if_its_own_predecessor(self):
        self.subscribe(self.create_course(self.past_offering, self.salsa4))

        self.assertEqual(self.recommended(), [])

        self.salsa4.predecessors.add(self.salsa4)

        self.assertEqual(self.recommended(), [self.course])

    def recommend_training(self, requires_completion=False):
        self.course.delete()
        training = self.create_type("Training")
        CourseTypeRecommendation.objects.create(
            course_type=training,
            participant_of=self.salsa3,
            requires_completion=requires_completion,
        )
        return training

    def attend_alongside_next_offering(self):
        self.attended.course.offering = self.offering
        self.attended.course.save()

    def test_companion_is_recommended_alongside_the_course(self):
        training = self.create_course(self.offering, self.recommend_training())
        self.attend_alongside_next_offering()

        self.assertEqual(self.recommended(), [training])
        self.assertFalse(training.is_user_eligible_for_early_signup(self.user))

    def test_companion_requiring_completion_waits_for_the_course_to_end(self):
        training_type = self.recommend_training(requires_completion=True)
        training = self.create_course(self.offering, training_type)

        self.assertEqual(self.recommended(), [training])

        self.attend_alongside_next_offering()

        self.assertEqual(self.recommended(), [])

    def test_predecessor_which_is_also_recommending_allows_overlap(self):
        CourseTypeRecommendation.objects.create(
            course_type=self.salsa4, participant_of=self.salsa3
        )
        self.attend_alongside_next_offering()

        self.assertEqual(self.recommended(), [self.course])
        self.assertFalse(self.course.is_user_eligible_for_early_signup(self.user))

    def test_only_the_next_companion_session_is_shown_on_top(self):
        training_type = self.recommend_training()
        later_offering = self.create_offering("Later", start_in_days=30, active=True)
        later = self.create_course(later_offering, training_type)
        sooner = self.create_course(self.offering, training_type)
        self.subscribe(self.create_course(self.past_offering, training_type))
        sections = [{"courses": [later, sooner]}]

        section = recommended_section(self.user, sections)

        self.assertEqual(section["courses"], [sooner])
        self.assertTrue(later.is_recommended)

    def test_offering_page_lists_recommendation(self):
        user_logged_in.disconnect(UserProfile.set_language)
        self.addCleanup(user_logged_in.connect, UserProfile.set_language)
        with translation.override("en"):
            url = reverse("courses:offering_by_id", args=[self.offering.pk])

        self.assertNotContains(self.client.get(url), "Recommended for you")

        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertContains(response, "Recommended for you")
        # Top block and regular list, each as table row and as mobile entry
        self.assertContains(response, 'aria-label="Recommended for you"', count=4)

    def test_course_list_plugin_shows_the_users_subscription_status(self):
        self.subscribe(self.course, SubscribeState.NEW)
        plugin = add_plugin(
            Placeholder.objects.create(slot="main_content"), "CourseListPlugin", "en"
        )
        request = RequestFactory().get("/en/")
        request.user = self.user
        request.session = {}
        request.LANGUAGE_CODE = "en"

        with translation.override("en"):
            html = ContentRenderer(request).render_plugin(
                plugin, SekizaiContext({"request": request})
            )

        self.assertIn("Subscription received", html)

    def test_course_list_does_not_share_recommendations_between_users(self):
        user_logged_in.disconnect(UserProfile.set_language)
        self.addCleanup(user_logged_in.connect, UserProfile.set_language)
        with translation.override("en"):
            url = reverse("courses:list")

        later = self.create_offering("Later", start_in_days=30, active=True)
        self.create_course(later, self.salsa4)

        self.client.force_login(self.user)
        # One block for all offerings
        self.assertContains(self.client.get(url), 'id="recommended-courses"', count=1)

        self.client.force_login(
            User.objects.create_user(username="other", email="o@x.ch")
        )
        self.assertNotContains(self.client.get(url), "Recommended for you")

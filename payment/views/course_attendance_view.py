from datetime import datetime
from zoneinfo import ZoneInfo

from django.views.generic import TemplateView

from courses.models import (
    Course,
)
from payment.views.lesson_attendance_check_view import LessonAttendanceCheckView
from payment.views.teachers_of_course_only import TeacherOfCourseOnly


class CourseAttendanceView(TemplateView, TeacherOfCourseOnly):
    template_name = "payment/courses/attendance.html"

    def get_context_data(self, **kwargs):
        course: Course = (
            Course.objects.filter(id=kwargs.get("course"))
            .prefetch_related("subscriptions", "lesson_occurrences__attendances")
            .first()
        )
        context = super().get_context_data(**kwargs)
        context["course"] = course
        context["now"] = datetime.now(tz=ZoneInfo("Europe/Zurich"))
        context["check_open_lesson_ids"] = {
            lesson.id
            for lesson in course.lesson_occurrences.all()
            if LessonAttendanceCheckView.check_period_open(lesson)
        }
        return context

from django.urls import path

from courses import admin_views, views
from courses.api.views import (
    ChooseRoleApiView,
    ClaimSpotApiView,
    MyAttendanceApiView,
    RoomUsageApiView,
    SearchRoomApiView,
)

app_name = "courses"
urlpatterns = [
    # Public pages
    path("list/", views.course_list, name="list"),
    path(
        "list/<subscription_type>/<style_name>/", views.course_list, name="list_style"
    ),
    path("preview/", views.course_list_preview, name="list_preview"),
    path("archive/", views.archive, name="archive"),
    path("<int:course_id>/detail/", views.course_detail, name="course_detail"),
    path("<int:course_id>/calendar/", views.course_ical, name="course_ical"),
    path("auth/room/calendar/", views.room_calendar, name="room_calendar"),
    path("<int:course_id>/subscribe/", views.subscribe_form, name="subscribe"),
    path(
        "subscribe/<int:subscription_id>/cancel",
        views.cancel_subscription_from_waiting_list,
        name="cancel_subscription",
    ),
    path("offering/<int:offering_id>/", views.offering_by_id, name="offering_by_id"),
    # Restricted pages
    path("auth/teachers", views.teachers_overview, name="teachers_overview"),
    path(
        "auth/teachers/<int:teacher_id>",
        views.teacher_lessons,
        name="teacher_lessons",
    ),
    path(
        "auth/subscriptions", views.subscription_overview, name="subscription_overview"
    ),
    path("auth/export/", views.export_summary, name="export_summary"),
    path("auth/export/excel", views.export_summary_excel, name="export_summary_excel"),
    path(
        "auth/export/<int:offering_id>/",
        views.export_offering_summary,
        name="export_offering_summary",
    ),
    path(
        "auth/export/<int:offering_id>/excel",
        views.export_offering_summary_excel,
        name="export_offering_summary_excel",
    ),
    path(
        "auth/offering/<int:offering_id>/",
        views.offering_overview,
        name="offering_overview",
    ),
    path(
        "admin/voucher_generate/",
        admin_views.voucher_generation_view,
        name="voucher_generation",
    ),
    path("api/my-attendance/", MyAttendanceApiView.as_view(), name="my_attendance"),
    path("api/choose-role/", ChooseRoleApiView.as_view(), name="choose_role"),
    path("api/claim-spot/", ClaimSpotApiView.as_view(), name="claim_spot"),
    path("api/room-usage/", RoomUsageApiView.as_view(), name="room_usage"),
    path("api/search-room/", SearchRoomApiView.as_view(), name="search_room"),
    path(
        "api/room-access-code/<int:pk>/reveal/",
        views.reveal_room_access_code,
        name="reveal_room_access_code",
    ),
]

import base64
from datetime import datetime, time, timedelta
from io import BytesIO
from urllib.parse import parse_qsl, urlencode

import qrcode
from django import forms
from django.contrib import admin, messages
from django.contrib.admin.widgets import AdminDateWidget
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from qrcode.image.svg import SvgPathImage

from utils.export import export_csv
from utils.plots import DataSeries, plot_figure, stacked_time_series_chart

from .models import Destination, ShortLink, Source, Visit


def qr_code_data_uri(value):
    image = qrcode.make(value, image_factory=SvgPathImage)
    buffer = BytesIO()
    image.save(buffer)
    encoded_svg = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded_svg}"


def visit_csv_rows(visits):
    yield [
        "visit_id",
        "source_id",
        "source_description",
        "destination_id",
        "destination_url",
        "short_link_tag",
        "visited_at",
    ]
    rows = visits.order_by("visited_at", "id").values_list(
        "id",
        "short_link__source_id",
        "short_link__source__description",
        "short_link__destination_id",
        "short_link__destination__url",
        "short_link__tag",
        "visited_at",
    )
    for *values, visited_at in rows.iterator(chunk_size=2000):
        yield [*values, visited_at.isoformat()]


def start_of_day(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def visit_date_range(date_from, date_to):
    return {
        "visited_at__gte": start_of_day(date_from),
        "visited_at__lt": start_of_day(date_to + timedelta(days=1)),
    }


def chart_date_field(help_text):
    return forms.DateField(
        required=False,
        input_formats=["%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"],
        widget=AdminDateWidget(attrs={"placeholder": "DD.MM.YYYY"}, format="%d.%m.%Y"),
        help_text=(
            "Enter as DD.MM.YYYY (for example 05.10.2026) or pick a date from "
            f"the calendar. {help_text}"
        ),
        error_messages={
            "invalid": "Enter a date as DD.MM.YYYY, for example 05.10.2026."
        },
    )


class VisitChartForm(forms.Form):
    source = forms.ModelChoiceField(
        queryset=Source.objects.order_by("description"),
        required=False,
        help_text="Leave blank to show all sources as a stacked chart.",
    )
    destination = forms.ModelChoiceField(queryset=Destination.objects.order_by("url"))
    date_from = chart_date_field("Leave blank to start 29 days before today.")
    date_to = chart_date_field("Leave blank to end today.")

    def clean(self):
        cleaned_data = super().clean()
        if self.has_error("date_from") or self.has_error("date_to"):
            return cleaned_data

        today = timezone.localdate()
        date_from = cleaned_data["date_from"] or today - timedelta(days=29)
        date_to = cleaned_data["date_to"] or today

        if date_from > date_to:
            raise ValidationError(
                f"The start date ({date_from:%d.%m.%Y}) must not be after the end "
                f"date ({date_to:%d.%m.%Y})."
            )

        cleaned_data["date_from"] = date_from
        cleaned_data["date_to"] = date_to
        return cleaned_data


class ShortenedUrlForm(forms.ModelForm):
    source = forms.ModelChoiceField(queryset=Source.objects.order_by("description"))
    destination = forms.ModelChoiceField(queryset=Destination.objects.order_by("url"))
    destination_parameters = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "Enter ordinary destination query parameters, for example "
            "campaign=autumn&f=partner-a. They are passed on unchanged."
        ),
    )

    class Meta:
        model = ShortLink
        fields = ("description", "source", "destination", "requires_login")
        help_texts = {
            "description": (
                "Optional label to help identify this short URL in the admin."
            ),
        }

    def clean_destination_parameters(self):
        value = self.cleaned_data["destination_parameters"]
        try:
            parameters = parse_qsl(
                value, keep_blank_values=True, strict_parsing=bool(value)
            )
        except ValueError as error:
            raise ValidationError("Enter parameters in the form name=value.") from error

        if any(not name for name, _ in parameters):
            raise ValidationError("Destination parameter names must not be empty.")

        return parameters


@admin.register(Source)
class SourceAdmin(admin.ModelAdmin):
    list_display = ("id", "description")
    search_fields = ("description",)
    change_list_template = "admin/url_shortener/source/change_list.html"

    def get_urls(self):
        urls = super().get_urls()
        create_url = [
            path(
                "create-shortened-url/",
                self.admin_site.admin_view(self.create_shortened_url_view),
                name="url_shortener_create_shortened_url",
            ),
        ]
        return create_url + urls

    def create_shortened_url_view(self, request):
        if not request.user.has_perm("url_shortener.add_shortlink"):
            raise PermissionDenied

        form = ShortenedUrlForm(request.POST or None)
        generated_url = None
        qr_code_data = None

        if request.method == "POST" and form.is_valid():
            short_link = form.save()
            generated_url = short_link.short_url() + (
                f"?{urlencode(form.cleaned_data['destination_parameters'])}"
                if form.cleaned_data["destination_parameters"]
                else ""
            )
            qr_code_data = qr_code_data_uri(generated_url)

        context = {
            **self.admin_site.each_context(request),
            "form": form,
            "generated_url": generated_url,
            "qr_code_data": qr_code_data,
            "title": "Create shortened URL",
        }
        return render(
            request, "admin/url_shortener/source/create_shortened_url.html", context
        )


@admin.register(ShortLink)
class ShortLinkAdmin(admin.ModelAdmin):
    list_display = (
        "tag",
        "copy_short_url",
        "description",
        "source",
        "destination",
        "deactivated",
        "requires_login",
        "created_at",
    )
    list_select_related = ("source", "destination")
    list_filter = ("deactivated", "requires_login")
    search_fields = ("tag", "description", "source__description", "destination__url")
    readonly_fields = ("tag", "created_at")
    change_form_template = "admin/url_shortener/shortlink/change_form.html"
    fieldsets = (
        ("Short URL", {"fields": ("tag", "description")}),
        ("Routing", {"fields": ("source", "destination")}),
        (
            "Availability",
            {
                "fields": (
                    "deactivated",
                    "requires_login",
                    "valid_from",
                    "valid_until",
                    "created_at",
                )
            },
        ),
    )

    class Media:
        js = ("url_shortener/copy_link.js",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name in ("source", "destination"):
            # editing one here would redirect every link that shares it
            formfield.widget.can_change_related = False
            formfield.widget.can_delete_related = False
        return formfield

    @admin.display(description="Short URL")
    def copy_short_url(self, obj):
        return format_html(
            '<button type="button" class="button" data-copy-link="{}">Copy link</button>',
            obj.short_url(),
        )

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.has_visits:
            return (*self.readonly_fields, "source", "destination")
        return self.readonly_fields

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        if obj is not None:
            short_url = obj.short_url()
            context.update(
                {
                    "short_url": short_url,
                    "qr_code_data": qr_code_data_uri(short_url),
                    "visits_url": (
                        reverse("admin:url_shortener_visit_changelist")
                        + f"?{urlencode({'short_link__id__exact': obj.id})}"
                    ),
                    "chart_url": (
                        reverse("admin:url_shortener_visit_chart")
                        + f"?{urlencode({'destination': obj.destination_id})}"
                    ),
                }
            )
        return super().render_change_form(request, context, add, change, form_url, obj)


@admin.register(Destination)
class DestinationAdmin(admin.ModelAdmin):
    list_display = ("id", "label", "url")
    search_fields = ("label", "url")
    actions = ("export_visits_csv",)
    change_form_template = "admin/url_shortener/destination/change_form.html"

    def render_change_form(
        self, request, context, add=False, change=False, form_url="", obj=None
    ):
        if obj is not None:
            context["chart_url"] = (
                reverse("admin:url_shortener_visit_chart")
                + f"?{urlencode({'destination': obj.id})}"
            )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def has_export_visits_permission(self, request):
        return request.user.has_perm("url_shortener.view_visit")

    @admin.action(
        description="Download all visits to selected destination as CSV",
        permissions=["export_visits"],
    )
    def export_visits_csv(self, request, queryset):
        destinations = list(queryset[:2])
        if len(destinations) != 1:
            self.message_user(
                request,
                "Select exactly one destination to export its visits.",
                level=messages.ERROR,
            )
            return None

        destination = destinations[0]
        rows = visit_csv_rows(Visit.objects.filter(short_link__destination=destination))
        return export_csv(f"visits-to-destination-{destination.id}", rows)


@admin.register(Visit)
class VisitAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "short_link",
        "source",
        "destination",
        "visited_at",
    )
    list_select_related = ("short_link__source", "short_link__destination")
    readonly_fields = ("short_link", "visited_at")
    change_list_template = "admin/url_shortener/visit/change_list.html"

    # Visits are recorded by the redirect view only and must not be edited
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(ordering="short_link__source", description="Source")
    def source(self, obj):
        return obj.short_link.source

    @admin.display(ordering="short_link__destination", description="Destination")
    def destination(self, obj):
        return obj.short_link.destination

    def report_view(self, view):
        def wrapper(request):
            if not self.has_view_permission(request):
                raise PermissionDenied
            return view(request)

        return self.admin_site.admin_view(wrapper)

    def get_urls(self):
        urls = super().get_urls()
        report_urls = [
            path(
                "dashboard/",
                self.report_view(self.dashboard_view),
                name="url_shortener_visit_dashboard",
            ),
            path(
                "export/",
                self.report_view(self.export_all_visits_view),
                name="url_shortener_visit_export",
            ),
            path(
                "chart/export/",
                self.report_view(self.chart_export_view),
                name="url_shortener_visit_chart_export",
            ),
            path(
                "chart/",
                self.report_view(self.chart_view),
                name="url_shortener_visit_chart",
            ),
        ]
        return report_urls + urls

    def dashboard_view(self, request):
        today = timezone.localdate()
        last_7_days_start = start_of_day(today - timedelta(days=6))
        last_30_days_visits = Visit.objects.filter(
            visited_at__gte=start_of_day(today - timedelta(days=29))
        )
        visit_totals = last_30_days_visits.aggregate(
            today_visits=Count("id", filter=Q(visited_at__gte=start_of_day(today))),
            last_7_days_visits=Count("id", filter=Q(visited_at__gte=last_7_days_start)),
            last_30_days_visits=Count("id"),
        )
        top_destinations = list(
            last_30_days_visits.values(
                "short_link__destination_id", "short_link__destination__url"
            )
            .annotate(visits=Count("id"))
            .order_by("-visits", "short_link__destination__url")[:5]
        )
        for destination in top_destinations:
            destination["chart_url"] = (
                reverse("admin:url_shortener_visit_chart")
                + "?"
                + urlencode({"destination": destination["short_link__destination_id"]})
            )

        context = {
            **self.admin_site.each_context(request),
            "title": "URL shortener dashboard",
            **visit_totals,
            "top_sources": (
                last_30_days_visits.values(
                    "short_link__source_id", "short_link__source__description"
                )
                .annotate(visits=Count("id"))
                .order_by("-visits", "short_link__source__description")[:5]
            ),
            "top_destinations": top_destinations,
        }
        return render(request, "admin/url_shortener/visit/dashboard.html", context)

    def export_all_visits_view(self, request):
        return export_csv("all-visits", visit_csv_rows(Visit.objects.all()))

    def chart_selection(self, form):
        date_from = form.cleaned_data["date_from"]
        date_to = form.cleaned_data["date_to"]
        source = form.cleaned_data["source"]
        destination = form.cleaned_data["destination"]
        visits = Visit.objects.filter(
            short_link__destination=destination,
            **visit_date_range(date_from, date_to),
        )
        if source:
            visits = visits.filter(short_link__source=source)
        return source, destination, date_from, date_to, visits

    def chart_export_view(self, request):
        form = VisitChartForm(request.GET)
        if not form.is_valid():
            return HttpResponseBadRequest("Choose a valid chart before exporting it.")

        _, destination, date_from, date_to, visits = self.chart_selection(form)
        return export_csv(
            f"visits-to-destination-{destination.id}-{date_from}-to-{date_to}",
            visit_csv_rows(visits),
        )

    def chart_view(self, request):
        form = VisitChartForm(request.GET or None)
        context = {
            **self.admin_site.each_context(request),
            "form": form,
            "media": self.media + form.media,
            "title": "Visits per day",
        }

        if form.is_valid():
            source, destination, date_from, date_to, visits = self.chart_selection(form)
            count_entries = list(
                visits.annotate(day=TruncDate("visited_at"))
                .values(
                    "day",
                    "short_link__source_id",
                    "short_link__source__description",
                )
                .annotate(count=Count("id"))
            )
            source_entries = sorted(
                {
                    (
                        entry["short_link__source_id"],
                        entry["short_link__source__description"],
                    )
                    for entry in count_entries
                },
                key=lambda entry: (entry[1], entry[0]),
            )
            counts_by_day_and_source = {
                (entry["day"], entry["short_link__source_id"]): entry["count"]
                for entry in count_entries
            }
            days = [
                date_from + timedelta(days=offset)
                for offset in range((date_to - date_from).days + 1)
            ]
            series = [
                DataSeries(
                    name=source_description,
                    values=[
                        counts_by_day_and_source.get((day, source_id), 0)
                        for day in days
                    ],
                )
                for source_id, source_description in source_entries
            ]

            context.update(
                {
                    "destination": destination,
                    "date_from": date_from,
                    "date_to": date_to,
                    "series": series,
                    "chart": plot_figure(stacked_time_series_chart(days, series))
                    if series
                    else None,
                    "csv_export_url": (
                        reverse("admin:url_shortener_visit_chart_export")
                        + "?"
                        + urlencode(
                            {
                                "source": source.id if source else "",
                                "destination": destination.id,
                                "date_from": date_from.isoformat(),
                                "date_to": date_to.isoformat(),
                            }
                        )
                    ),
                }
            )

        return render(request, "admin/url_shortener/visit/chart.html", context)

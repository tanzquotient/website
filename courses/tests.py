from datetime import date, datetime
from decimal import Decimal

from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.utils import timezone, translation

from courses.models import Style
from utils.export import export_csv
from utils.tables.cell import Cell


class DataFill(TestCase):
    def setUp(self):
        s = Style(name="Social 1")
        s.save()

    def test_something(self):
        pass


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

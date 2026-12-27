from django import template

from courses.models import Offering
from payment.permissions import can_complete_courses

register = template.Library()


@register.inclusion_tag(
    filename="finance/offering/teachers/table.html", takes_context=True
)
def teachers_table(context, offering: Offering):
    from payment import services

    _, data = services.offering_finance_teachers(
        [offering],
        use_html=True,
        can_complete=can_complete_courses(context["request"].user),
    )
    return {"data": data}

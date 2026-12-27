from django.db import models
from django.utils.translation import gettext_lazy as _


class CourseTypeRecommendation(models.Model):
    """
    Recommends a course type to the participants of another one.
    Unlike predecessors, this does not allow for early sign-up.
    """

    course_type = models.ForeignKey(
        "CourseType", on_delete=models.CASCADE, related_name="recommendations"
    )
    participant_of = models.ForeignKey(
        "CourseType",
        on_delete=models.CASCADE,
        related_name="+",
        verbose_name=_("Recommend to participants of"),
    )
    requires_completion = models.BooleanField(
        default=False,
        help_text=_(
            "If checked, only courses starting after the participant's last lesson "
            "are recommended. Otherwise also those running at the same time."
        ),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["course_type", "participant_of"],
                name="unique_course_type_recommendation",
            )
        ]

    def __str__(self) -> str:
        return f"{self.course_type} ← {self.participant_of}"

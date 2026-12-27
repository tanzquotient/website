from django.conf import settings
from django.db import models


class StudentValidityGrant(models.Model):
    """A student validity set manually by staff instead of through Switch edu-ID."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="student_validity_grants",
        on_delete=models.CASCADE,
    )
    valid_until = models.DateField()
    motivation = models.TextField()
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        on_delete=models.SET_NULL,
    )
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at"]

    def __str__(self) -> str:
        return f"{self.user} until {self.valid_until}"

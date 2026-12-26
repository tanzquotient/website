from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import (
    CASCADE,
    SET_NULL,
    DateTimeField,
    ForeignKey,
    Model,
    OneToOneField,
)
from django.utils.translation import gettext_lazy as _


class ActiveTeacher(Model):
    """A member of the "Active teachers" group.

    These rows decide who is a member, the Django group only mirrors them.
    """

    user = OneToOneField(
        to=settings.AUTH_USER_MODEL,
        related_name="active_teacher",
        on_delete=CASCADE,
        verbose_name=_("User"),
    )
    manually_added_at = DateTimeField(
        verbose_name=_("Manually added at"), blank=True, null=True, editable=False
    )
    manually_added_by = ForeignKey(
        to=settings.AUTH_USER_MODEL,
        related_name="+",
        on_delete=SET_NULL,
        blank=True,
        null=True,
        editable=False,
        verbose_name=_("Manually added by"),
    )

    class Meta:
        verbose_name = _("Active teacher")
        verbose_name_plural = _("Active teachers")

    def clean(self) -> None:
        if self.user_id and not self.user.is_active:
            raise ValidationError({"user": _("This account is deactivated.")})

    def __str__(self) -> str:
        return self.user.get_full_name() or self.user.get_username()

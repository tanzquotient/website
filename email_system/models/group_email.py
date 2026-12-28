from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db.models import (
    SET_NULL,
    BooleanField,
    CharField,
    DateTimeField,
    ForeignKey,
)
from django.utils.translation import gettext_lazy as _
from djangocms_text.fields import HTMLField
from parler.models import TranslatableModel, TranslatedFields

from utils import TranslationUtils


class GroupEmail(TranslatableModel):
    target_group = ForeignKey(
        verbose_name=_("Target group"),
        to=Group,
        related_name="tq_emails",
        on_delete=SET_NULL,
        blank=True,
        null=True,
    )
    reply_to = ForeignKey(
        verbose_name=_("Reply-To address"),
        to="TqEmailAddress",
        related_name="group_email_reply_tos",
        on_delete=SET_NULL,
        blank=True,
        null=True,
    )
    include_unsubscribe = BooleanField(
        verbose_name=_("Include unsubscribe"),
        default=False,
        help_text=_(
            "Add List-Unsubscribe headers and an unsubscribe link to the email. "
            "REQUIRED for marketing/newsletter emails."
        ),
    )
    schedule_send = DateTimeField(
        blank=True,
        null=True,
        help_text=(
            "When the email should be dispatched automatically. "
            "Won't be dispatched if empty."
        ),
    )

    # Translated fields
    translations = TranslatedFields(
        subject=CharField(verbose_name=_("Subject"), max_length=100, blank=False),
        message=HTMLField(
            verbose_name=_("Message"), blank=False, help_text=_("Content of the email")
        ),
    )

    def clean(self) -> None:
        super().clean()
        if self.schedule_send and not self.target_group_id:
            raise ValidationError(
                {"target_group": _("A scheduled email needs a target group.")}
            )

    def is_dispatched(self) -> bool:
        return self.generated_emails.exists()

    def get_recipients(self):
        return self.target_group.user_set.filter(is_active=True)

    def __str__(self):
        return (
            TranslationUtils.get_text_with_language_fallback(self, "subject")
            or "<no subject>"
        )

    class Meta:
        verbose_name = _("Group Email")

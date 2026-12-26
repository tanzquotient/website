from django.db import models


class SwitchData(models.Model):
    """A user's linked Switch edu-ID, with the claims received at the last sign-in.

    The edu-ID's verified email addresses are added to the user's email
    addresses instead (see courses.services.edu_id).
    """

    user_profile = models.OneToOneField(
        "UserProfile",
        primary_key=True,
        related_name="switch_data",
        on_delete=models.CASCADE,
    )
    swiss_edu_person_unique_id = models.CharField(
        max_length=255,
        unique=True,
        verbose_name="swissEduPersonUniqueID",
        help_text="Long-lived identifier of the person in Switch edu-ID.",
    )
    given_name = models.CharField(max_length=150)
    family_name = models.CharField(max_length=150)
    name_verified = models.BooleanField(
        default=False,
        help_text="Whether an organisation provided the name, rather than the "
        "user typing it in.",
    )
    affiliations = models.JSONField(
        default=list,
        blank=True,
        help_text="swissEduIDLinkedAffiliation, e.g. student@ethz.ch.",
    )
    verified_at = models.DateTimeField(
        auto_now=True,
        help_text="When Switch edu-ID last provided these claims.",
    )

    class Meta:
        verbose_name_plural = "switch data"

    def is_student(self) -> bool:
        return any(a.startswith("student@") for a in self.affiliations)

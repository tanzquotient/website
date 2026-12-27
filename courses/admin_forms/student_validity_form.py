from django import forms
from django.utils import timezone

from courses.models.user_profile import EDU_ID_STUDENT_VALIDITY


class StudentValidityForm(forms.Form):
    _selected_action = forms.CharField(widget=forms.MultipleHiddenInput)
    valid_until = forms.DateField(
        label="Student status valid until",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    motivation = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Why the student status is granted, e.g. the document checked.",
    )

    def clean_valid_until(self):
        valid_until = self.cleaned_data["valid_until"]
        today = timezone.localdate()
        if valid_until < today:
            raise forms.ValidationError("The date cannot be in the past.")
        if valid_until > today + EDU_ID_STUDENT_VALIDITY:
            raise forms.ValidationError(
                f"The date can be at most {EDU_ID_STUDENT_VALIDITY.days} days "
                "from today."
            )
        return valid_until

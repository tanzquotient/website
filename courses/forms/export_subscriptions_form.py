from django import forms


class ExportSubscriptionsForm(forms.Form):
    format = forms.ChoiceField(
        choices=[
            ("csv", "CSV"),
            ("xlsx", "Excel (XLSX)"),
            ("csv_google", "CSV for Google Contacts"),
            ("vcard", "vCard"),
        ],
        widget=forms.RadioSelect,
        initial="csv",
        label="Format",
    )

# Define a new User admin
import contextlib

from allauth.account.models import EmailAddress
from django import forms
from django.contrib import admin
from django.contrib.admin.exceptions import NotRegistered
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from hijack.contrib.admin import HijackUserAdminMixin

from courses.admin_actions import grant_student_validity, make_inactive
from courses.models import StudentValidityGrant, Subscribe, UserProfile
from groups.definitions import GroupDefinitions
from payment.permissions import can_view_finance_data
from tq_website.user_label import user_label


class UserFullNameChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return user_label(obj)


class UserFullNameMultipleChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return user_label(obj)


class UserFullNameAdminMixin:
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        User = get_user_model()

        if db_field.remote_field and db_field.remote_field.model == User:
            kwargs["form_class"] = UserFullNameChoiceField

        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        User = get_user_model()

        if db_field.remote_field and db_field.remote_field.model == User:
            kwargs["form_class"] = UserFullNameMultipleChoiceField

        return super().formfield_for_manytomany(db_field, request, **kwargs)


class SubscribeInlineForUser(admin.TabularInline):
    model = Subscribe
    extra = 1
    fk_name = "user"
    can_delete = False

    raw_id_fields = ("course", "partner")
    readonly_fields = (
        "state",
        "matching_state",
        "usi",
    )


class EmailAddressForm(forms.ModelForm):
    class Meta:
        model = EmailAddress
        fields = ("email", "verified", "primary")

    def _get_validation_exclusions(self):
        # "one primary per user" is checked by the formset over all rows,
        # per row it would reject moving the primary flag to another address
        return super()._get_validation_exclusions() | {"primary"}


class EmailAddressFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        primaries = [
            form
            for form in self.forms
            if form.cleaned_data.get("primary") and not form.cleaned_data.get("DELETE")
        ]
        if len(primaries) > 1:
            raise forms.ValidationError("Only one email address can be primary.")
        if not primaries and self._primary_email():
            raise forms.ValidationError(
                "Mark another address as primary, the account needs one."
            )

    def _primary_email(self):
        primary = EmailAddress.objects.filter(user=self.instance, primary=True)
        return primary.values_list("email", flat=True).first()

    def save(self, commit=True):
        if commit:
            previous = self._primary_email()
            # demote first, else the database sees two primaries while saving
            demoted = [
                form.instance.pk
                for form in self.initial_forms
                if not form.cleaned_data.get("primary")
                or form.cleaned_data.get("DELETE")
            ]
            EmailAddress.objects.filter(pk__in=demoted).update(primary=False)
        saved = super().save(commit)
        # the account keeps its own copy, which mail is sent to
        if commit:
            current = self._primary_email()
            if current and current != previous:
                self.instance.email = current
                self.instance.save(update_fields=["email"])
        return saved


class EmailAddressInline(admin.TabularInline):
    model = EmailAddress
    form = EmailAddressForm
    formset = EmailAddressFormSet
    extra = 0


class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    # Set through edu-ID or the grant_student_validity action, which logs it.
    readonly_fields = ["address", "student_validity"]

    def get_exclude(self, request, obj=None):
        # the bank account is never editable, only shown as read-only
        if can_view_finance_data(request.user):
            return ["bank_account"]
        return [
            "bank_account",
            "ahv_number",
            "zemis_number",
            "residence_permit",
            "fixed_hourly_wage",
        ]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if can_view_finance_data(request.user):
            return [*fields, "bank_account"]
        return fields


class StudentValidityGrantInline(admin.TabularInline):
    model = StudentValidityGrant
    fk_name = "user"
    extra = 0
    can_delete = False
    fields = readonly_fields = ["valid_until", "motivation", "issued_by", "issued_at"]

    def has_add_permission(self, request, obj=None):
        return False


class TQUserAdmin(HijackUserAdminMixin, UserAdmin):
    list_display = ("id",) + UserAdmin.list_display + ("is_active",)
    inlines = list(UserAdmin.inlines) + [
        EmailAddressInline,
        UserProfileInline,
        StudentValidityGrantInline,
        SubscribeInlineForUser,
    ]
    list_filter = UserAdmin.list_filter + (
        "profile__newsletter",
        "profile__get_involved",
    )
    actions = [make_inactive, grant_student_validity] + list(UserAdmin.actions)

    def has_grant_student_status_permission(self, request):
        return request.user.has_perm("courses.add_studentvaliditygrant")

    def get_hijack_user(self, instance) -> User:
        return instance

    # accounts are only created through the website
    def has_add_permission(self, request):
        return False

    # deleting cascades to teaching and attendance history, deactivate instead
    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_superuser and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    # permissions are only given through groups
    def get_fieldsets(self, request, obj=None):
        return [
            (
                title,
                {
                    **options,
                    "fields": [f for f in options["fields"] if f != "user_permissions"],
                },
            )
            for title, options in super().get_fieldsets(request, obj)
        ]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        is_superuser = request.user.is_superuser
        disabled_fields = set()

        # Prevent non-superusers from editing other permissions
        if not is_superuser:
            disabled_fields |= {
                "username",
                "is_superuser",
            }

        # Prevent non-superusers from editing their own permissions
        if not is_superuser and obj is not None and obj == request.user:
            disabled_fields |= {
                "is_staff",
                "is_superuser",
                "groups",
            }

        for f in disabled_fields:
            if f in form.base_fields:
                form.base_fields[f].disabled = True

        groups = form.base_fields.get("groups")
        if groups and obj is not None:
            names = GroupDefinitions.automatic_names()
            current = sorted(
                obj.groups.filter(name__in=names).values_list("name", flat=True)
            )
            groups.queryset = groups.queryset.exclude(name__in=names)
            groups.help_text = "Managed automatically: " + (", ".join(current) or "-")

        return form

    def save_related(self, request, form, formsets, change):
        # saving replaces all groups, and the automatic ones are not in the field
        if "groups" in form.cleaned_data:
            automatic = form.instance.groups.filter(
                name__in=GroupDefinitions.automatic_names()
            )
            form.cleaned_data["groups"] = [*form.cleaned_data["groups"], *automatic]
        super().save_related(request, form, formsets, change)


# Re-register UserAdmin
with contextlib.suppress(NotRegistered):
    admin.site.unregister(User)

admin.site.register(User, TQUserAdmin)

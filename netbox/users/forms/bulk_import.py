from django import forms
from django.utils.translation import gettext_lazy as _

from users.choices import TokenVersionChoices
from users.models import *
from utilities.forms import CSVModelForm
from utilities.forms.fields import CSVModelChoiceField, CSVModelMultipleChoiceField

__all__ = (
    'GroupImportForm',
    'OwnerGroupImportForm',
    'OwnerImportForm',
    'TokenImportForm',
    'UserImportForm',
)


class GroupImportForm(CSVModelForm):

    class Meta:
        model = Group
        fields = ('name', 'description')


class UserImportForm(CSVModelForm):

    class Meta:
        model = User
        fields = (
            'username', 'first_name', 'last_name', 'email', 'password', 'is_active', 'is_superuser'
        )

    def save(self, *args, **kwargs):
        # Set the hashed password
        self.instance.set_password(self.cleaned_data.get('password'))

        return super().save(*args, **kwargs)


class TokenImportForm(CSVModelForm):
    version = forms.ChoiceField(
        choices=TokenVersionChoices,
        initial=TokenVersionChoices.V2,
        required=False,
        help_text=_("Specify version 1 or 2 (v2 will be used by default)")
    )

    class Meta:
        model = Token
        fields = ('user', 'version', 'enabled', 'write_enabled', 'expires', 'description',)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Ignore the user field when updating an existing Token, so a Token's owner cannot be reassigned via
        # bulk import (consistent with the REST API & UI edit form). The headers are shared by every row, so
        # make a copy without the column rather than changing them in place.
        if self.instance.pk:
            self.fields.pop('user')
            self.headers = {k: v for k, v in self.headers.items() if k != 'user'}


class OwnerGroupImportForm(CSVModelForm):

    class Meta:
        model = OwnerGroup
        fields = (
            'name', 'description',
        )


class OwnerImportForm(CSVModelForm):
    group = CSVModelChoiceField(
        queryset=OwnerGroup.objects.all(),
        required=False,
        to_field_name='name',
    )
    user_groups = CSVModelMultipleChoiceField(
        queryset=Group.objects.all(),
        required=False,
        to_field_name='name',
    )
    users = CSVModelMultipleChoiceField(
        queryset=User.objects.all(),
        required=False,
        to_field_name='username',
    )

    class Meta:
        model = Owner
        fields = (
            'group', 'name', 'description', 'user_groups', 'users',
        )

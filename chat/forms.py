import re

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm

User = get_user_model()


# Names that would let an account pose as the platform or its team.
RESERVED_USERNAMES = frozenset((
    'admin', 'administrator', 'moderator', 'mod', 'root', 'staff', 'support', 'suport',
    'system', 'sistem', 'security', 'securitate', 'micutu', 'official', 'oficial', 'video', 'apel',
))
USERNAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{2,29}')


class RegistrationForm(UserCreationForm):
    """Public sign-up form: username + optional email + validated password.

    Password strength is enforced by AUTH_PASSWORD_VALIDATORS via the parent
    UserCreationForm. Email is optional and unverified, so a duplicate is accepted
    silently: an error would tell strangers which addresses have an account.
    """

    email = forms.EmailField(required=False)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ('username', 'email')

    def clean_username(self):
        # Existing accounts keep their names. New ones must be typeable and mentionable,
        # and cannot imitate another user through letter case or look-alike characters.
        username = self.cleaned_data['username']
        if not USERNAME_RE.fullmatch(username) or username[-1] in '.-':
            raise forms.ValidationError(
                'Folosește 3–30 de caractere: litere fără diacritice, cifre, punct, _ sau -.',
            )
        if (username.casefold() in RESERVED_USERNAMES
                or User.objects.filter(username__iexact=username).exists()):
            raise forms.ValidationError('Acest nume nu este disponibil.')
        return username

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data.get('email', '')
        if commit:
            user.save()
        return user

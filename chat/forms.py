from django import forms
from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.cache import cache

from .security import bump_rate, client_ip

User = get_user_model()


class RateLimitedAdminAuthenticationForm(AdminAuthenticationForm):
    def clean(self):
        username = (self.data.get('username') or '').strip().lower()[:150]
        keys = [f'login-rl:ip:{client_ip(self.request)}', f'login-rl:user:{username}']
        if any(cache.get(key, 0) >= settings.LOGIN_RATE_LIMIT for key in keys):
            raise forms.ValidationError('Prea multe încercări eșuate. Așteaptă câteva minute.')
        try:
            return super().clean()
        except forms.ValidationError:
            for key in keys:
                bump_rate(key, 600)
            raise


class RegistrationForm(UserCreationForm):
    """Public sign-up form: username + optional email + validated password.

    Password strength is enforced by AUTH_PASSWORD_VALIDATORS via the parent
    UserCreationForm. Email is optional but, when given, must be unique.
    """

    email = forms.EmailField(required=False)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ('username', 'email')

    def clean_email(self):
        email = self.cleaned_data.get('email', '').strip()
        if email and User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('Există deja un cont cu acest email.')
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data.get('email', '')
        if commit:
            user.save()
        return user

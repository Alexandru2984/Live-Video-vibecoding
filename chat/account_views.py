"""Sign-up, sign-in, account recovery, profile and account security pages."""

import json
import re
import time

import segno
from django.conf import settings
from django.contrib import messages as flash
from django.contrib.auth import get_user_model, login, logout, views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.views import redirect_to_login
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from . import two_factor
from .forms import RegistrationForm
from .groups import notify_room, notify_user
from .models import (
    ChatRoom, DeviceSession, Message, MessageReaction, MessageReport, RoomPreference,
    SavedMessage, TwoFactor, UserBlock, UserProfile,
)
from .security import (
    bump_rate as _bump_rate, client_ip as _client_ip, login_rate_blocked, login_rate_keys,
    remember_device, valid_text,
)
from .serializers import default_color
from .uploads import UploadError, replace_avatar

# Failed-login window (seconds) for the per-IP/per-username counters.
LOGIN_RATE_WINDOW = 600
# How long a correct password stays valid while the second factor is requested.
PENDING_LOGIN_SECONDS = 300
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
RATE_MESSAGE = 'Prea multe încercări eșuate. Așteaptă câteva minute.'


def safe_next(request, url):
    allowed = url_has_allowed_host_and_scheme(
        url or '', {request.get_host()}, require_https=request.is_secure(),
    )
    return url if allowed else ''


def end_other_sessions(user, keep=None):
    """Sign out every other device and close the sockets those sessions opened."""
    Session.objects.filter(device__user=user).exclude(session_key=keep).delete()
    notify_user(user.pk, {'type': 'session_check'})


def register(request):
    """Public self-registration with per-IP rate limiting."""
    if not settings.ALLOW_REGISTRATION:
        return HttpResponseForbidden('Înregistrarea este dezactivată.')
    if request.user.is_authenticated:
        return redirect('chat:index')

    next_url = safe_next(request, request.POST.get('next', request.GET.get('next', '')))
    rate_error = None
    if request.method == 'POST':
        ip = _client_ip(request)
        cache_key = f'registration-rl:{ip}'
        attempts = _bump_rate(f'registration-attempts:{ip}', 3600)
        if (cache.get(cache_key, 0) >= settings.REGISTRATION_RATE_LIMIT
                or attempts > max(settings.REGISTRATION_RATE_LIMIT * 4, 20)):
            rate_error = 'Prea multe înregistrări de la această adresă. Încearcă mai târziu.'
            form = RegistrationForm()
        else:
            form = RegistrationForm(request.POST)
            if form.is_valid():
                user = form.save()
                # Count only successful registrations against the limit.
                _bump_rate(cache_key, 3600)
                login(request, user)
                response = redirect(next_url or 'chat:index')
                remember_device(response, user.username)
                return response
    else:
        form = RegistrationForm()

    return render(request, 'registration/register.html', {
        'form': form,
        'rate_error': rate_error,
        'next': next_url,
    })


class CustomLoginView(auth_views.LoginView):
    """Login with brute-force protection and an optional second factor.

    Failed attempts are counted per client IP and per target username (so a
    distributed attack on one account is also slowed). Successful logins are
    never counted; a blocked attempt is not counted either.
    """

    template_name = 'registration/login.html'
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        self._rate_keys = login_rate_keys(request)
        if login_rate_blocked(self._rate_keys):
            kwargs = self.get_form_kwargs()
            kwargs.pop('data', None)
            kwargs.pop('files', None)
            form = self.get_form_class()(**kwargs)
            return self.render_to_response(self.get_context_data(
                form=form, rate_error=RATE_MESSAGE,
            ))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        for key in getattr(self, '_rate_keys', []):
            _bump_rate(key, LOGIN_RATE_WINDOW)
        return super().form_invalid(form)

    def form_valid(self, form):
        user = form.get_user()
        if two_factor.is_enabled(user):
            # Not authenticated yet: only this short-lived marker is stored.
            self.request.session['pending_login'] = {
                'user': user.pk, 'hash': user.get_session_auth_hash(),
                'at': int(time.time()), 'next': str(self.get_success_url()),
            }
            return redirect('chat:login_verify')
        response = super().form_valid(form)
        remember_device(response, user.username)
        return response

    def get_success_url(self):
        return self.get_redirect_url() or reverse_lazy('chat:index')


def _pending_user(request):
    pending = request.session.get('pending_login')
    if not pending or time.time() - pending['at'] > PENDING_LOGIN_SECONDS:
        return None, None
    user = get_user_model().objects.filter(pk=pending['user'], is_active=True).first()
    # A password change in the meantime voids the first step.
    if user is None or not constant_time_compare(pending['hash'], user.get_session_auth_hash()):
        return None, None
    return user, pending


@require_http_methods(['GET', 'POST'])
def login_verify(request):
    """Second login step: a TOTP code or one of the recovery codes."""
    user, pending = _pending_user(request)
    if user is None:
        request.session.pop('pending_login', None)
        return redirect('chat:login')
    error = None
    if request.method == 'POST':
        code = request.POST.get('code', '')[:32]
        # Six digits are guessable: count every attempt against the account.
        if _bump_rate(f'login-2fa:{user.pk}', LOGIN_RATE_WINDOW) > settings.LOGIN_RATE_LIMIT:
            error = RATE_MESSAGE
        elif two_factor.verify_totp(user, code) or two_factor.use_recovery_code(user, code):
            cache.delete(f'login-2fa:{user.pk}')
            request.session.pop('pending_login', None)
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            response = redirect(safe_next(request, pending['next']) or 'chat:index')
            remember_device(response, user.username)
            return response
        else:
            error = 'Codul nu este corect sau a fost deja folosit.'
    return render(request, 'registration/login_verify.html', {'error': error})


@require_http_methods(['GET', 'POST'])
def account_recover(request):
    """Set a new password with a recovery code; no email address is involved."""
    if request.user.is_authenticated:
        return redirect('chat:security')
    error, form = None, None
    username = request.POST.get('username', '').strip()[:150]
    if request.method == 'POST':
        keys = login_rate_keys(request)
        user = get_user_model().objects.filter(username=username, is_active=True).first()
        code = request.POST.get('code', '')[:32]
        if login_rate_blocked(keys):
            error = RATE_MESSAGE
        elif user is None or not two_factor.has_recovery_code(user, code):
            for key in keys:
                _bump_rate(key, LOGIN_RATE_WINDOW)
            error = 'Numele de utilizator și codul nu se potrivesc.'
        else:
            form = SetPasswordForm(user, request.POST)
            if form.is_valid():
                with transaction.atomic():
                    used = two_factor.use_recovery_code(user, code)
                    if used:
                        form.save()
                if used:
                    end_other_sessions(user)
                    flash.success(request, 'Parola a fost schimbată. Conectează-te cu parola nouă.')
                    return redirect('chat:login')
                error = 'Codul a fost deja folosit.'
    return render(request, 'registration/recover.html', {
        'error': error, 'form': form, 'username': username,
    })


def staff_login(request, extra_context=None):
    """Replace the admin's own form with the site login and its protections."""
    target = safe_next(request, request.GET.get('next')) or reverse('admin:index')
    if not request.user.is_authenticated:
        return redirect_to_login(target, reverse('chat:login'))
    if not request.user.is_staff:
        raise PermissionDenied
    if not staff_has_permission(request):
        flash.error(request, 'Activează verificarea în doi pași pentru a deschide administrarea.')
        return redirect('chat:security')
    return redirect(target)


def staff_has_permission(request):
    user = request.user
    return user.is_active and user.is_staff and (
        not settings.STAFF_2FA_REQUIRED or two_factor.is_enabled(user)
    )


class CustomLogoutView(auth_views.LogoutView):
    next_page = reverse_lazy('chat:index')


class CustomPasswordChangeView(auth_views.PasswordChangeView):
    template_name = 'registration/password_change.html'
    success_url = reverse_lazy('chat:security')

    def post(self, request, *args, **kwargs):
        self._rate_keys = [
            f'pwchange-rl:user:{request.user.pk}',
            f'pwchange-rl:ip:{_client_ip(request)}',
        ]
        if any(cache.get(k, 0) >= settings.LOGIN_RATE_LIMIT for k in self._rate_keys):
            kwargs = self.get_form_kwargs()
            kwargs.pop('data', None)
            kwargs.pop('files', None)
            form = self.get_form_class()(**kwargs)
            return self.render_to_response(self.get_context_data(
                form=form, rate_error=RATE_MESSAGE,
            ))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        for key in getattr(self, '_rate_keys', []):
            _bump_rate(key, LOGIN_RATE_WINDOW)
        return super().form_invalid(form)

    def form_valid(self, form):
        response = super().form_valid(form)
        # The session key was rotated; let the middleware register the new one right away.
        self.request.session.pop('seen_at', None)
        end_other_sessions(self.request.user, keep=self.request.session.session_key)
        flash.success(
            self.request, 'Parola a fost schimbată. Celelalte dispozitive au fost deconectate.',
        )
        return response


def _password_confirmed(request):
    """Re-check the password before a sensitive change; returns an error message or None."""
    keys = [f'reauth-rl:user:{request.user.pk}', f'reauth-rl:ip:{_client_ip(request)}']
    if any(cache.get(key, 0) >= settings.LOGIN_RATE_LIMIT for key in keys):
        return RATE_MESSAGE
    if not request.user.check_password(request.POST.get('password', '')):
        for key in keys:
            _bump_rate(key, LOGIN_RATE_WINDOW)
        return 'Parolă incorectă.'
    return None


def _describe_agent(agent):
    """A recognisable label; the raw header is shown to nobody."""
    browser = next((label for token, label in (
        ('Edg/', 'Edge'), ('OPR/', 'Opera'), ('SamsungBrowser/', 'Samsung Internet'),
        ('Firefox/', 'Firefox'), ('FxiOS/', 'Firefox'), ('CriOS/', 'Chrome'),
        ('Chrome/', 'Chrome'), ('Safari/', 'Safari'),
    ) if token in agent), 'Browser necunoscut')
    system = next((label for token, label in (
        ('iPhone', 'iPhone'), ('iPad', 'iPad'), ('Android', 'Android'), ('Windows', 'Windows'),
        ('Mac OS X', 'macOS'), ('CrOS', 'ChromeOS'), ('Linux', 'Linux'),
    ) if token in agent), '')
    return f'{browser} pe {system}' if system else browser


@login_required
@require_http_methods(['GET', 'POST'])
def security_view(request):
    """Second factor, recovery codes and active logins."""
    user = request.user
    error, codes = None, None
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'enable':
            # The recovery codes issued below can set a new password, so an open
            # session alone must not be enough to get them.
            error = _password_confirmed(request)
            if error is not None:
                pass
            elif _bump_rate(f'login-2fa:{user.pk}', LOGIN_RATE_WINDOW) > settings.LOGIN_RATE_LIMIT:
                error = RATE_MESSAGE
            elif two_factor.verify_totp(user, request.POST.get('code', '')[:16], confirm=True):
                codes = two_factor.generate_recovery_codes(user)
                end_other_sessions(user, keep=request.session.session_key)
            else:
                error = 'Codul nu este corect. Verifică ora telefonului și încearcă din nou.'
        elif action in ('disable', 'codes'):
            error = _password_confirmed(request)
            if error is None and action == 'disable':
                TwoFactor.objects.filter(user=user).delete()
                flash.success(request, 'Verificarea în doi pași a fost dezactivată.')
                return redirect('chat:security')
            if error is None:
                codes = two_factor.generate_recovery_codes(user)
        elif action == 'end_others':
            end_other_sessions(user, keep=request.session.session_key)
            flash.success(request, 'Celelalte dispozitive au fost deconectate.')
            return redirect('chat:security')
        else:
            return HttpResponse(status=400)
    enabled = two_factor.is_enabled(user)
    context = {
        'error': error, 'codes': codes, 'enabled': enabled,
        'codes_left': two_factor.remaining_recovery_codes(user),
    }
    if not enabled and 'setup' in request.GET:
        factor = two_factor.start_enrolment(user)
        context |= {
            'setup_secret': two_factor.read_secret(factor),
            'setup_qr': segno.make(
                two_factor.provisioning_uri(factor), error='m',
            ).svg_data_uri(scale=5, border=2, light='#fff'),
        }
    devices = list(DeviceSession.objects.filter(
        user=user, session__expire_date__gt=timezone.now(),
    )[:20])
    for device in devices:
        device.label = _describe_agent(device.user_agent)
        device.is_current = device.session_id == request.session.session_key
    context['devices'] = devices
    return render(request, 'registration/security.html', context)


@login_required
def profile_view(request):
    """Self-service user profile page with custom status, bio, avatar color, and stats."""
    if request.method == 'POST':
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        try:
            if request.FILES.get('avatar') or 'remove_avatar' in request.POST:
                if _bump_rate(f'avatar:{request.user.pk}', 3600) > 20:
                    raise UploadError('Ai schimbat poza de prea multe ori. Revino mai târziu.')
                replace_avatar(profile, request.FILES.get('avatar'))
        except UploadError as error:
            flash.error(request, str(error))
            return redirect('chat:profile')
        text = [request.POST.get(key) or '' for key in ('bio', 'status_emoji', 'status_text')]
        if not all(map(valid_text, text)):
            return HttpResponse(status=400)
        profile.bio = (request.POST.get('bio') or '').strip()[:300]
        profile.status_emoji = (request.POST.get('status_emoji') or '').strip()[:16]
        profile.status_text = (request.POST.get('status_text') or '').strip()[:80]
        raw_color = (request.POST.get('avatar_color') or '').strip()
        # The colour picker always sends a value; the automatic colour is not a choice.
        chosen = HEX_COLOR_RE.fullmatch(raw_color) and raw_color != default_color(
            request.user.username)
        profile.avatar_color = raw_color if chosen else ''
        if 'dm_preference' in request.POST:
            profile.allow_new_direct_messages = (
                request.POST.get('allow_new_direct_messages') == 'on'
            )
            profile.send_read_receipts = request.POST.get('send_read_receipts') == 'on'
        profile.save()
        flash.success(request, 'Profilul tău a fost actualizat.')
        return redirect('chat:profile')

    profile = UserProfile.objects.filter(user=request.user).first()
    if profile is None:
        profile = UserProfile(user=request.user)
    stats = {
        'messages_sent': Message.objects.filter(user=request.user).count(),
        'rooms_owned': ChatRoom.objects.filter(owner=request.user).count(),
        'rooms_joined': request.user.joined_rooms.count(),
        'reactions_received': MessageReaction.objects.filter(message__user=request.user).count(),
    }
    return render(request, 'registration/profile.html', {
        'profile': profile,
        'default_color': default_color(request.user.username),
        'stats': stats,
        'blocks': UserBlock.objects.filter(
            blocker=request.user).select_related('blocked').order_by('blocked__username'),
    })


@login_required
def account_export(request):
    """Self-service GDPR/privacy export of the user's own account data and messages."""
    if _bump_rate(f'account-export:{request.user.pk}', 60) > 3:
        return JsonResponse({'error': 'Prea multe exporturi.'}, status=429)
    profile = UserProfile.objects.filter(user=request.user).first()
    own_messages = list(
        Message.objects.filter(user=request.user)
        .select_related('room')
        .order_by('-id')[:1001]
    )
    payload = {
        'username': request.user.username,
        'email': request.user.email,
        'date_joined': timezone.localtime(request.user.date_joined).isoformat(),
        'profile': {
            'bio': profile.bio if profile else '',
            'status_emoji': profile.status_emoji if profile else '',
            'status_text': profile.status_text if profile else '',
            'avatar_color': profile.avatar_color if profile else '',
            'allow_new_direct_messages': profile.allow_new_direct_messages if profile else True,
            'send_read_receipts': profile.send_read_receipts if profile else True,
        },
        'owned_rooms': list(
            ChatRoom.objects.filter(owner=request.user).values_list('name', flat=True)
        ),
        'room_preferences': list(RoomPreference.objects.filter(user=request.user).values(
            'room__name', 'is_favorite', 'last_read_id',
        )),
        'saved_message_ids': list(SavedMessage.objects.filter(user=request.user).values_list(
            'message_id', flat=True,
        )),
        'blocked_users': list(
            UserBlock.objects.filter(blocker=request.user).values_list(
                'blocked__username', flat=True)
        ),
        'reports': list(MessageReport.objects.filter(reporter=request.user).values(
            'message_id', 'category', 'details',
        )),
        'messages_truncated': len(own_messages) > 1000,
        'messages': [
            {
                'id': m.id,
                'room': m.room.name,
                'kind': m.kind,
                'content': m.content,
                'timestamp': timezone.localtime(m.timestamp).isoformat(),
            }
            for m in own_messages[:1000]
        ],
    }
    resp = HttpResponse(
        json.dumps(payload, ensure_ascii=False, indent=2),
        content_type='application/json; charset=utf-8',
    )
    resp['Content-Disposition'] = content_disposition_header(
        True, f'{request.user.username}-data-export.json',
    )
    return resp


@login_required
def delete_account(request):
    """Self-service account deletion; requires the current password.

    Hard delete: the user's messages and private owned rooms cascade with the
    account, so the data actually leaves the database and private rooms never
    become orphaned without an owner.
    """
    error = None
    if request.method == 'POST':
        rate_keys = [
            f'delacc-rl:user:{request.user.pk}',
            f'delacc-rl:ip:{_client_ip(request)}',
        ]
        if any(cache.get(k, 0) >= settings.LOGIN_RATE_LIMIT for k in rate_keys):
            error = RATE_MESSAGE
        elif request.user.check_password(request.POST.get('password', '')):
            user = request.user
            with transaction.atomic():
                private_rooms = list(
                    ChatRoom.objects.filter(
                        Q(owner=user, is_private=True) | Q(dm_user_low=user) | Q(dm_user_high=user)
                    ).values_list('pk', flat=True)
                )
                ChatRoom.objects.filter(owner=user, is_private=True).delete()
                # A public room keeps someone in charge when it has a moderator.
                for public_room in ChatRoom.objects.filter(owner=user):
                    heir = public_room.moderators.exclude(pk=user.pk).order_by('pk').first()
                    if heir is not None:
                        ChatRoom.objects.filter(pk=public_room.pk).update(owner=heir)
                        public_room.moderators.remove(heir)
                user.delete()
            logout(request)
            for room_id in private_rooms:
                notify_room(room_id, {'type': 'room_deleted'})
            flash.success(request, 'Contul și mesajele tale au fost șterse definitiv.')
            return redirect('chat:index')
        else:
            for k in rate_keys:
                _bump_rate(k, LOGIN_RATE_WINDOW)
            error = 'Parolă incorectă.'
    return render(request, 'registration/delete_account.html', {'error': error})

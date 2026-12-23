import secrets
import time

from django.db import IntegrityError
from django.utils import timezone
from django.utils.cache import patch_cache_control, patch_vary_headers

from .context import indexable_page
from .models import DeviceSession
from .security import trusted_proxy


class TrustedProxyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Only the configured proxy may tell Django that TLS terminated upstream.
        if not trusted_proxy(request.META.get('REMOTE_ADDR', '')):
            request.META.pop('HTTP_X_FORWARDED_PROTO', None)
        return self.get_response(request)


class DeviceSessionMiddleware:
    """Keep the account's list of active logins current without a write per request."""

    REFRESH_SECONDS = 300

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and request.session.session_key:
            now = int(time.time())
            if now - request.session.get('seen_at', 0) >= self.REFRESH_SECONDS:
                request.session['seen_at'] = now
                try:
                    DeviceSession.objects.update_or_create(
                        session_id=request.session.session_key,
                        defaults={
                            'user': request.user, 'last_seen': timezone.now(),
                            'user_agent': request.META.get('HTTP_USER_AGENT', '')[:255],
                        },
                    )
                except IntegrityError:
                    pass  # The session ended in a concurrent request.
        return self.get_response(request)


class ContentSecurityPolicyMiddleware:
    """Attach a per-request CSP nonce and emit a Content-Security-Policy header.

    The nonce is exposed as ``request.csp_nonce`` (and via the context
    processor below) so inline <script> tags can opt in with
    ``nonce="{{ csp_nonce }}"``. Scripts without the nonce — e.g. an injected
    ``<script>`` from a stored-XSS attempt — are blocked by the browser.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.csp_nonce = secrets.token_urlsafe(16)
        response = self.get_response(request)
        response.setdefault(
            'Content-Security-Policy',
            self._policy(request.csp_nonce, request.get_host()),
        )
        response.setdefault(
            'Permissions-Policy',
            'camera=(self), microphone=(self), display-capture=(self), geolocation=()',
        )
        response.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
        if (response.status_code != 200 or not indexable_page(request)):
            response.setdefault('X-Robots-Tag', 'noindex, nofollow')
        is_invite = request.path.startswith('/join/')
        if is_invite:
            # Keeps the token from other sites. "no-referrer" would also make browsers send
            # "Origin: null" with the form, which CSRF protection rejects.
            response['Referrer-Policy'] = 'same-origin'
            response['X-Robots-Tag'] = 'noindex, nofollow'
        browser_cache = getattr(response, 'browser_cache_seconds', None)
        if browser_cache:
            patch_cache_control(response, private=True, max_age=browser_cache, immutable=True)
            patch_vary_headers(response, ('Cookie',))
        elif is_invite or (getattr(request, 'user', None) and request.user.is_authenticated):
            # Authenticated lobby/API responses can include private rooms and TURN credentials.
            patch_cache_control(response, private=True, no_store=True, max_age=0)
            patch_vary_headers(response, ('Cookie',))
        return response

    @staticmethod
    def _policy(nonce, host):
        # Everything is self-hosted: no CDN hosts anywhere. A host source in
        # script-src would also bypass the nonce (any library on that CDN
        # becomes loadable by injected markup), so keep the list tight.
        return '; '.join([
            "default-src 'self'",
            f"script-src 'self' 'nonce-{nonce}'",
            "style-src 'self'",
            "worker-src 'self'",
            "manifest-src 'self'",
            "font-src 'self'",
            "img-src 'self' data: blob:",
            "media-src 'self' blob: mediastream:",
            # Only our own socket endpoint; stun:/turn: so WebRTC ICE works.
            f"connect-src 'self' wss://{host} stun: turn: turns:",
            "frame-ancestors 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "object-src 'none'",
        ])


def csp_nonce(request):
    """Template context processor exposing the current request's CSP nonce."""
    return {'csp_nonce': getattr(request, 'csp_nonce', '')}

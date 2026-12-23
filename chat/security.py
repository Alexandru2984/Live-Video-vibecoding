import hashlib
import logging
import re
import secrets
import unicodedata
from ipaddress import ip_address

from django.conf import settings
from django.core import signing
from django.core.cache import cache


def trusted_proxy(remote_addr):
    try:
        peer = ip_address(remote_addr)
    except ValueError:
        return False
    return any(peer in network for network in settings.TRUSTED_PROXY_NETWORKS)


def client_ip(request):
    remote_addr = request.META.get('REMOTE_ADDR', '')
    if trusted_proxy(remote_addr):
        for header in ('HTTP_CF_CONNECTING_IP', 'HTTP_X_REAL_IP'):
            try:
                return str(ip_address(request.META.get(header, '').strip()))
            except ValueError:
                continue
    try:
        return str(ip_address(remote_addr))
    except ValueError:
        return 'unknown'


def bump_rate(key, window):
    """Atomically count one event; retry if the counter expires during increment."""
    for _ in range(3):
        if cache.add(key, 1, window):
            return 1
        try:
            return cache.incr(key)
        except ValueError:
            continue
    # Fail closed if a rapidly expiring or evicting cache cannot retain the counter.
    return 2 ** 63 - 1


def username_digest(raw_username):
    username = unicodedata.normalize('NFKC', raw_username.strip()[:150]).casefold()
    return hashlib.sha256(username.encode('utf-8', 'replace')).hexdigest()


DEVICE_COOKIE = 'device' if settings.DEBUG else '__Host-device'
DEVICE_COOKIE_AGE = 180 * 24 * 3600


def remember_device(response, username):
    """Mark a browser that completed a login (OWASP device cookie)."""
    value = signing.dumps(
        {'u': username_digest(username), 'id': secrets.token_hex(8)}, salt='chat.device',
    )
    response.set_cookie(
        DEVICE_COOKIE, value, max_age=DEVICE_COOKIE_AGE, secure=not settings.DEBUG,
        httponly=True, samesite='Lax',
    )


def login_rate_keys(request):
    digest = username_digest(request.POST.get('username', ''))
    account_key = f'login-rl:user:{digest}'
    # Strangers share one budget per account. A browser that has signed in before gets
    # its own, so an attacker cannot lock the owner out by failing on purpose.
    try:
        device = signing.loads(
            request.COOKIES.get(DEVICE_COOKIE, ''), salt='chat.device', max_age=DEVICE_COOKIE_AGE,
        )
        if device['u'] == digest:
            account_key = f'login-rl:device:{device["id"]}'
    except (signing.BadSignature, KeyError, TypeError):
        pass
    return [f'login-rl:ip:{client_ip(request)}', account_key]


def login_rate_blocked(keys):
    limit = settings.LOGIN_RATE_LIMIT
    if any(cache.get(key, 0) >= limit for key in keys):
        return True
    # Reserve a separate attempt budget before password hashing. Parallel
    # requests cannot all pass the failed-attempt check before any fail.
    return any(bump_rate(f'{key}:attempt', 600) > limit * 2 for key in keys)


MAX_DATABASE_ID = 2 ** 63 - 1


def valid_id(value):
    return type(value) is int and 0 < value <= MAX_DATABASE_ID


def parse_id(value):
    if not value or len(value) > 19 or not value.isascii() or not value.isdecimal():
        return None
    number = int(value)
    return number if valid_id(number) else None


def valid_text(value):
    if not isinstance(value, str) or '\x00' in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


_INVITE_PATH = re.compile(r'/join/[^/\s?]+')


def redact_invite_path(text):
    return _INVITE_PATH.sub('/join/[redacted]', text)


class RedactInviteFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        redacted = redact_invite_path(message)
        if message != redacted:
            record.msg = redacted
            record.args = ()
        return True


def scrub_error_event(event, hint):
    request = event.get('request', {})
    if 'url' in request:
        request['url'] = redact_invite_path(request['url'])
    request.pop('query_string', None)
    request.pop('data', None)
    return event

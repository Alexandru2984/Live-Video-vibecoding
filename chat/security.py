import logging
import re
from ipaddress import ip_address

from django.conf import settings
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
    """Atomically count one event; returns the count inside the window."""
    if cache.add(key, 1, window):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        cache.add(key, 1, window)
        return 1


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

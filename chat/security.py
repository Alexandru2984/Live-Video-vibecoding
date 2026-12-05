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

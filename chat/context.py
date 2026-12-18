from django.conf import settings
from django.utils.encoding import iri_to_uri


def indexable_page(request):
    """Only anonymous public pages may advertise a canonical URL to crawlers."""
    match = request.resolver_match
    public_page = bool(match and match.view_name in (
        'chat:index', 'chat:room', 'chat:help', 'chat:privacy',
    ))
    clean_directory = not (match and match.view_name == 'chat:index' and request.GET)
    return public_page and clean_directory and not request.user.is_authenticated


def site_metadata(request):
    origin = settings.PUBLIC_ORIGIN or request.build_absolute_uri('/').rstrip('/')
    return {
        'seo_indexable': indexable_page(request),
        'site_origin': origin,
        'canonical_url': origin + iri_to_uri(request.path),
        'registration_open': settings.ALLOW_REGISTRATION,
    }

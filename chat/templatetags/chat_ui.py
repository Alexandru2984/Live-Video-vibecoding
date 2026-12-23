from django import template
from django.contrib.staticfiles.storage import staticfiles_storage
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe

from chat.directory import own_rooms
from chat.live import online_accounts
from chat.models import Notification, RoomCategory
from chat.serializers import default_color, person

register = template.Library()

@register.filter
def breakable(name):
    """Allow a long room name to wrap after its underscores."""
    return mark_safe('_<wbr>'.join(escape(part) for part in name.split('_')))


@register.simple_tag
def icon(name, label=''):
    """An icon from the self-hosted sprite; decorative unless it has a label."""
    url = staticfiles_storage.url('icons.svg')
    if label:
        return format_html(
            '<svg class="icon" role="img" aria-label="{}"><use href="{}#{}"/></svg>',
            label, url, name)
    return format_html(
        '<svg class="icon" aria-hidden="true"><use href="{}#{}"/></svg>', url, name)


@register.simple_tag
def avatar(user, size=''):
    """Initials on a colour, or the uploaded picture. Colours are applied by core.js (CSP)."""
    look = person(user)
    css = f'avatar avatar-{size}' if size else 'avatar'
    if look['avatar']:
        return format_html('<img class="{}" src="{}" alt="" loading="lazy">', css, look['avatar'])
    return format_html(
        '<span class="{}" data-color="{}" aria-hidden="true">{}</span>',
        css, look['color'] or default_color(user.username), user.username[:2])


@register.simple_tag(takes_context=True)
def sidebar(context):
    """Navigation data for signed-in pages, computed once per render."""
    user = context['user']
    online = online_accounts()
    groups, direct = [], []
    for room in own_rooms(user):
        if room.is_direct:
            room.other = room.other_participant(user)
            room.other_online = room.other.pk in online
            direct.append(room)
        else:
            groups.append(room)
    return {
        'groups': groups, 'direct': direct, 'categories': RoomCategory.choices,
        'mentions': Notification.objects.filter(user=user, read_at__isnull=True).count(),
        'unread_direct': sum(1 for room in direct if room.unread_count),
    }

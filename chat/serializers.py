"""The one representation of a message shared by pages, JSON endpoints and sockets."""

from django.db.models import Exists, OuterRef
from django.utils import timezone

from .models import Message, SavedMessage

AVATAR_COLORS = (
    '#b3432b', '#8a5a00', '#4f6b1f', '#1f6f5c', '#1d6a8c', '#3f5bb0', '#7a4aa8', '#a83f78',
)


def default_color(username):
    """Same result as avatarColor() in core.js."""
    value = 0
    for char in username:
        value = (value * 31 + ord(char)) & 0xffffffff
    return AVATAR_COLORS[value % len(AVATAR_COLORS)]


def person(user):
    """Public identity used wherever a name is drawn."""
    profile = getattr(user, 'profile', None)
    return {
        'avatar': f'/avatars/{profile.avatar_key}/' if profile and profile.avatar_key else '',
        'color': profile.avatar_color if profile else '',
    }


def room_messages(room, user=None):
    messages = Message.objects.filter(room=room).select_related(
        'user__profile', 'reply_to__user', 'attachment', 'game__host', 'game__guest',
        'poll__creator',
    ).prefetch_related('reactions__user', 'poll__options__votes__user')
    if user is not None:
        messages = messages.annotate(is_saved=Exists(
            SavedMessage.objects.filter(user=user, message=OuterRef('pk')),
        ))
    return messages


def serialize_message(message):
    posted = timezone.localtime(message.timestamp)
    data = {
        'id': message.id,
        'username': message.user.username,
        'message': message.content,
        'kind': message.kind,
        'timestamp': posted.strftime('%H:%M'),
        'iso': posted.isoformat(),
        'edited': message.edited_at is not None,
        'edited_iso': (
            timezone.localtime(message.edited_at).isoformat() if message.edited_at else None
        ),
        'is_pinned': message.is_pinned,
        'reply_to': message.serialize_reply(),
        'reactions': message.serialize_reactions(),
        'is_saved': getattr(message, 'is_saved', False),
        **person(message.user),
    }
    if message.kind in (Message.Kind.IMAGE, Message.Kind.VOICE) and hasattr(message, 'attachment'):
        data['attachment'] = message.attachment.serialize()
    elif message.kind == Message.Kind.POLL and hasattr(message, 'poll'):
        data['poll'] = message.poll.serialize()
    elif message.kind == Message.Kind.GAME and hasattr(message, 'game'):
        from .games import serialize_game
        data['game'] = serialize_game(message.game)
    return data

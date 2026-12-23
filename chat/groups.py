import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


def room_group_name(room_id):
    """Use the immutable database identity, even when a room name is reused."""
    return f'chat_{room_id}'


def user_group_name(user_id):
    """All sockets of one account, across rooms and devices."""
    return f'user_{user_id}'


def inbox_group_name(user_id):
    return f'inbox_{user_id}'


def _publish(group, event):
    """Publish a committed change without undoing a successful database operation."""
    try:
        async_to_sync(get_channel_layer().group_send)(group, event)
    except (RedisError, TimeoutError):
        logger.warning('A live notification could not be delivered.')


def notify_room(room_id, event):
    _publish(room_group_name(room_id), event)


def notify_user(user_id, event):
    _publish(user_group_name(user_id), event)


def notify_inbox(user_id, payload):
    _publish(inbox_group_name(user_id), {'type': 'inbox_event', 'payload': payload})

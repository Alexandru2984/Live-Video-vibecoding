"""Account-level live updates: the inbox socket, mentions and activity in followed rooms."""

import json
import logging
import re
import threading
from collections import Counter
from importlib import import_module
from types import SimpleNamespace

from asgiref.sync import sync_to_async
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.conf import settings
from django.contrib.auth import get_user, get_user_model

from .groups import inbox_group_name, notify_inbox, user_group_name
from .models import Message, Notification, RoomPreference, RoomSanction, UserBlock
from .security import bump_rate
from .serializers import person

logger = logging.getLogger(__name__)

MAX_INBOX_SOCKETS_PER_USER = 8
MAX_MENTIONS = 10
MENTION_RE = re.compile(r'(?<![\w@])@([A-Za-z0-9_.-]{1,150})')

# Per-process, like room presence.
_lock = threading.Lock()
_inbox_sockets = Counter()


def _inbox_open(user_id):
    with _lock:
        if (_inbox_sockets[user_id] >= MAX_INBOX_SOCKETS_PER_USER
                or _inbox_sockets.total() >= settings.MAX_SOCKET_CONNECTIONS):
            return False
        _inbox_sockets[user_id] += 1
        return True


def _inbox_close(user_id):
    with _lock:
        _inbox_sockets[user_id] -= 1
        if _inbox_sockets[user_id] <= 0:
            del _inbox_sockets[user_id]


def online_accounts():
    with _lock:
        return set(_inbox_sockets)


class SessionSocket(AsyncWebsocketConsumer):
    """A socket that stays valid only as long as the session that opened it."""

    async def ensure_authorized(self):
        if getattr(self, '_access_revoked', False):
            return False
        code = await self.revoked_code()
        if code is not None:
            self._access_revoked = True
            await self.close(code=code)
            return False
        return True

    @database_sync_to_async
    def revoked_code(self):
        return 4401 if self.current_account() is None else None

    def current_account(self):
        """The account behind the session now, or None after logout or deactivation."""
        if 'session' in self.scope:
            # Reload the session store: the handshake's cached session survives logout.
            session_store = import_module(settings.SESSION_ENGINE).SessionStore
            current = get_user(SimpleNamespace(
                session=session_store(session_key=self.scope['session'].session_key),
            ))
            return current if current.is_authenticated and current.pk == self.user.pk else None
        return get_user_model().objects.filter(pk=self.user.pk, is_active=True).first()


class InboxConsumer(SessionSocket):
    """Pushes mentions, direct messages and calls to every open page of an account."""

    joined = False

    async def connect(self):
        self.user = self.scope.get('user')
        if not self.user or not self.user.is_authenticated:
            await self.close(code=4401)
            return
        rate = await sync_to_async(bump_rate)(f'ws-rl:{self.user.pk}:inbox', 60)
        if rate > 60 or not _inbox_open(self.user.pk):
            await self.close(code=4429)
            return
        self.joined = True
        self.own_groups = (inbox_group_name(self.user.pk), user_group_name(self.user.pk))
        for group in self.own_groups:
            await self.channel_layer.group_add(group, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if self.joined:
            self.joined = False
            _inbox_close(self.user.pk)
            for group in self.own_groups:
                await self.channel_layer.group_discard(group, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        """This socket only delivers; there is nothing for a client to send."""

    async def inbox_event(self, event):
        if await self.ensure_authorized():
            await self.send(text_data=json.dumps(event['payload']))

    async def session_check(self, event):
        await self.ensure_authorized()

    async def block_changed(self, event):
        """Only room pages show blocked people."""


def _mentioned_names(text):
    names = set()
    for name in MENTION_RE.findall(text)[:MAX_MENTIONS]:
        names |= {name, name.rstrip('.-')}
    return names


def _follower_ids(room, online):
    """Online accounts that asked to hear about this room, without anyone banned from it."""
    if room.is_direct:
        return online & {room.dm_user_low_id, room.dm_user_high_id}
    if room.is_private:
        followers = set(room.members.filter(pk__in=online).values_list('pk', flat=True))
        followers |= online & {room.owner_id}
    else:
        followers = set(RoomPreference.objects.filter(
            room=room, is_favorite=True, user__in=online).values_list('user', flat=True))
    return followers - set(room.sanctions.active().filter(
        kind=RoomSanction.Kind.BAN).values_list('user', flat=True))


def _payload(kind, room, sender, text):
    return {
        'type': kind, 'room': room.name, 'direct': room.is_direct,
        'title': sender.username if room.is_direct else room.name,
        'from': sender.username, 'text': text, **person(sender),
    }


def announce_message(room, message):
    """Record mentions and replies, then tell interested accounts that are online."""
    sender = message.user
    blockers = set(UserBlock.objects.filter(blocked=sender).values_list('blocker', flat=True))
    excluded = blockers | {sender.pk}
    kinds = {}
    if not room.is_direct:
        parent = message.reply_to
        if parent is not None and parent.room_id == room.pk:
            kinds[parent.user_id] = Notification.Kind.REPLY
        if message.kind in Message.EDITABLE_KINDS:
            mentioned = get_user_model().objects.filter(
                username__in=_mentioned_names(message.content), is_active=True)
            kinds |= {user.pk: Notification.Kind.MENTION
                      for user in mentioned if room.can_access(user)}
        kinds = {user_id: kind for user_id, kind in kinds.items() if user_id not in excluded}
        Notification.objects.bulk_create(
            Notification(user_id=user_id, message=message, kind=kind)
            for user_id, kind in kinds.items()
        )
    online = online_accounts()
    text = message.summary(140)
    for user_id in ((_follower_ids(room, online) | kinds.keys()) & online) - excluded:
        notify_inbox(user_id, _payload(kinds.get(user_id, 'room'), room, sender, text))


def announce_call(room, caller):
    """Ring the other person when a direct call starts."""
    other = room.other_participant(caller)
    if other.pk in online_accounts():
        notify_inbox(other.pk, _payload('call', room, caller, 'Te sună'))

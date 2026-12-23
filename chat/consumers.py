import json
import logging
import re
import secrets
import threading
import time
from collections import Counter, defaultdict, deque

from channels.db import database_sync_to_async
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .board import add_stroke, clear_board, parse_stroke, snapshot, undo_stroke
from .commands import run_command
from .games import create_game, play, serialize_game
from .groups import room_group_name, user_group_name
from .live import SessionSocket, announce_call, announce_message
from .moderation import check_slow_mode, log_moderation
from .security import bump_rate, valid_id, valid_text
from .serializers import person, room_messages, serialize_message
from .models import (
    ALLOWED_REACTIONS,
    ChatRoom,
    Game,
    Message,
    MessageReaction,
    Poll,
    PollOption,
    PollVote,
    PostRefused,
)

logger = logging.getLogger(__name__)

# --- Limits / anti-abuse -----------------------------------------------------
MAX_MESSAGE_LENGTH = 2000          # characters; longer messages are rejected
RATE_LIMIT_COUNT = 10              # max chat messages...
RATE_LIMIT_WINDOW = 10.0          # ...per this many seconds, per connection
# WebRTC signalling payloads can be large (SDP), but cap them to avoid abuse.
MAX_SIGNAL_BYTES = 100_000

# Per-connection limits for the other inbound message types, per 10s window.
# Every inbound type must appear here: an unthrottled type that fans out via
# group_send lets one client amplify traffic to the whole room.
RATE_LIMITS = {
    'frame': (400, 10.0),
    'chat': (RATE_LIMIT_COUNT, RATE_LIMIT_WINDOW),
    'typing': (20, 10.0),
    # SDP renegotiation + trickle ICE bursts across a mesh of peers.
    'signal': (200, 10.0),
    'call': (20, 10.0),
    'delete': (10, 10.0),
    'edit': (15, 10.0),
    'react': (30, 10.0),
    'pin': (10, 10.0),
    'poll': (10, 10.0),
    'topic': (10, 10.0),
    'call_state': (20, 10.0),
    'call_reaction': (10, 10.0),
    'game': (20, 10.0),
    'board': (80, 10.0),
}

# Frequent events without message content may rely on a very recent authorization check.
# Removals and visibility changes send their own event, which is always checked.
STATUS_EVENTS = frozenset((
    'typing', 'presence', 'user_join', 'user_leave', 'call_hand', 'call_state', 'call_reaction',
    'board_event',
))
STATUS_RECHECK_SECONDS = 5.0

# --- Presence ---------------------------------------------------------------
# Per-process roster: room_group_name -> Counter(username -> open tab count).
# Accurate for the current single-process Daphne deployment. With a multi-worker
# Redis setup each process would only see its own connections, so presence would
# need a shared store (e.g. a Redis set) instead.
_presence_lock = threading.Lock()
_room_members = defaultdict(Counter)
_identities = {}


def _presence_add(room, username, identity=None):
    """Register one connection; returns the user's connection count afterwards."""
    with _presence_lock:
        _identities[username] = identity or {}
        _room_members[room][username] += 1
        return _room_members[room][username]


def _presence_remove(room, username):
    """Unregister one connection; returns the user's remaining connection count."""
    with _presence_lock:
        members = _room_members.get(room)
        if not members:
            return 0
        members[username] -= 1
        remaining = members[username]
        if remaining <= 0:
            del members[username]
        if not members:
            _room_members.pop(room, None)
        if not any(username in others for others in _room_members.values()):
            _identities.pop(username, None)
        return max(remaining, 0)


def _presence_profiles(usernames):
    with _presence_lock:
        return {name: _identities.get(name, {}) for name in usernames}


def _presence_list(room):
    with _presence_lock:
        return sorted(_room_members.get(room, {}))


# Sockets with the whiteboard open, by room; the board is dropped with the last one.
_board_viewers = Counter()

# --- Video call membership ---------------------------------------------------
# Peers are identified by a per-connection id, not by username: the same
# account may be open in several tabs/devices, and username-keyed signalling
# would deliver offers to all of them at once. Same single-process caveat as
# the presence roster above.
PEER_ID_RE = re.compile(r'^[0-9a-f]{16}$')
_call_members = defaultdict(set)
_room_peers = defaultdict(dict)


def _peer_register(room, peer_id, user_id):
    """Reserve capacity before opening a socket or broadcasting presence."""
    with _presence_lock:
        total = sum(len(peers) for peers in _room_peers.values())
        own = sum(
            list(peers.values()).count(user_id) for peers in _room_peers.values()
        )
        if (
            total >= settings.MAX_SOCKET_CONNECTIONS
            or own >= settings.MAX_SOCKET_CONNECTIONS_PER_USER
            or len(_room_peers.get(room, ())) >= settings.MAX_ROOM_CONNECTIONS
        ):
            return False
        _room_peers[room][peer_id] = user_id
        return True


def _peer_unregister(room, peer_id):
    with _presence_lock:
        peers = _room_peers.get(room)
        if peers:
            peers.pop(peer_id, None)
            if not peers:
                _room_peers.pop(room, None)


def _peer_in_call(room, peer_id):
    with _presence_lock:
        return peer_id in _call_members.get(room, ())


def _peer_group(room_group_name, peer_id):
    """Per-connection channel group for targeted WebRTC signalling."""
    return f'{room_group_name}.p.{peer_id}'


def _call_add(room, peer_id, cap):
    """Try to join the call; returns (joined, participant_count)."""
    with _presence_lock:
        members = _call_members[room]
        if peer_id in members:
            return True, len(members)
        if len(members) >= cap:
            return False, len(members)
        members.add(peer_id)
        return True, len(members)


def _call_remove(room, peer_id):
    """Leave the call; returns (was_member, participant_count)."""
    with _presence_lock:
        members = _call_members.get(room)
        if not members or peer_id not in members:
            return False, len(members or ())
        members.discard(peer_id)
        if not members:
            _call_members.pop(room, None)
            return True, 0
        return True, len(members)


def _call_count(room):
    with _presence_lock:
        return len(_call_members.get(room, ()))


class ChatConsumer(SessionSocket):
    """Per-room chat + WebRTC signalling.

    Security model:
      * Only authenticated users may connect at all (anonymous users could
        previously read every broadcast in a room).
      * The room must already exist (rooms are created through the HTTP view,
        not by merely opening a socket).
      * Outbound chat is rate-limited and length-capped per connection.
      * Identity (``from_user``) and system notification text are always
        derived server-side, never trusted from the client payload.
    """

    # Set only after the connection is fully accepted and registered; disconnect()
    # runs for rejected handshakes too, and must not tear down what never existed.
    joined = False
    board_open = False

    async def ensure_authorized(self):
        authorized = await super().ensure_authorized()
        if authorized:
            self._authorized_at = time.monotonic()
        return authorized

    @database_sync_to_async
    def revoked_code(self):
        """Close code when the session, account or room access is no longer valid."""
        current = self.current_account()
        if current is None and 'session' in self.scope:
            return 4401
        access = self.check_room(current)
        if access:
            return None
        return 4404 if access is None else 4403

    async def dispatch(self, message):
        # Recheck recipients as well as senders; a formerly public room may now be private.
        kind = message['type']
        if (
            self.joined and not kind.startswith('websocket.') and kind != 'room_deleted'
            and not (kind == 'member_kicked' and message['username'] == self.user.username)
            # Status events carry no content. Checking each one against the database would
            # let a single typing user cost several queries per participant.
            and not (
                kind in STATUS_EVENTS
                and time.monotonic() - self._authorized_at < STATUS_RECHECK_SECONDS
            )
            and not await self.ensure_authorized()
        ):
            return
        await super().dispatch(message)

    async def session_check(self, event):
        """Dispatch has already closed the socket if its session was revoked."""

    async def connect(self):
        self.room_name = self.scope['url_route']['kwargs']['room_name']
        self.room_id = None
        self.user = self.scope.get('user')
        self._buckets = {}

        # 1) Authentication is mandatory.
        if not self.user or not self.user.is_authenticated:
            logger.info('Rejected anonymous WebSocket connection to %s', self.room_name)
            await self.close(code=4401)  # 4401 = unauthorized (app-defined)
            return

        if await self.account_rate_limited('connect', 30, 60):
            await self.close(code=4429)
            return

        # 2) The room must exist; we do not auto-create rooms from a socket.
        #    Private rooms additionally require membership.
        access = await self.room_access()
        if access is None:
            logger.info('Rejected connection to missing room %s', self.room_name)
            await self.close(code=4404)  # 4404 = not found (app-defined)
            return
        if not access:
            logger.info('Rejected %s from private room %s', self.user.username, self.room_name)
            await self.close(code=4403)  # 4403 = forbidden (app-defined)
            return

        self.room_group_name = room_group_name(self.room_id)
        self.peer_id = secrets.token_hex(8)
        self.in_call = False
        self.peer_group_name = _peer_group(self.room_group_name, self.peer_id)
        self._authorized_at = time.monotonic()
        self.groups_joined = (
            self.room_group_name, self.peer_group_name, user_group_name(self.user.pk),
        )
        if not _peer_register(self.room_group_name, self.peer_id, self.user.pk):
            await self.close(code=4429)
            return
        try:
            for group in self.groups_joined:
                await self.channel_layer.group_add(group, self.channel_name)
            await self.accept()
        except BaseException:
            _peer_unregister(self.room_group_name, self.peer_id)
            for group in self.groups_joined:
                await self.channel_layer.group_discard(group, self.channel_name)
            raise
        self.joined = True
        logger.debug('User %s connected to room %s', self.user.username, self.room_name)

        # Tell this connection who it is (peer id for signalling) and the
        # current call size, before any broadcasts arrive.
        await self.send(text_data=json.dumps({
            'type': 'welcome',
            'peer_id': self.peer_id,
            'username': self.user.username,
            'call_count': _call_count(self.room_group_name),
        }))

        # Announce the user only on their first connection (not per extra tab).
        if _presence_add(self.room_group_name, self.user.username, self.identity) == 1:
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'user_join', 'username': self.user.username},
            )
        await self.broadcast_presence()

    async def disconnect(self, close_code):
        if not self.joined:
            return  # rejected handshake: nothing was registered
        _peer_unregister(self.room_group_name, self.peer_id)
        if self.in_call:
            _, count = _call_remove(self.room_group_name, self.peer_id)
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'call_leave', 'username': self.user.username,
                 'peer': self.peer_id, 'call_count': count},
            )
        if _presence_remove(self.room_group_name, self.user.username) == 0:
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'user_leave', 'username': self.user.username},
            )
        await self.broadcast_presence()
        await self.handle_board_close({})
        for group in self.groups_joined:
            await self.channel_layer.group_discard(group, self.channel_name)

    async def broadcast_presence(self):
        users = _presence_list(self.room_group_name)
        await self.channel_layer.group_send(self.room_group_name, {
            'type': 'presence', 'users': users, 'profiles': _presence_profiles(users),
        })

    async def presence(self, event):
        await self.send(text_data=json.dumps({
            'type': 'presence',
            'users': event['users'],
            'profiles': event['profiles'],
            'count': len(event['users']),
        }))

    # -- inbound ------------------------------------------------------------
    async def receive(self, text_data=None, bytes_data=None):
        if not self.user or not self.user.is_authenticated:
            return  # accepted sockets are always authenticated, but be safe

        if text_data is None or len(text_data.encode('utf-8')) > MAX_SIGNAL_BYTES:
            return
        if await self.is_rate_limited('frame'):
            return

        try:
            data = json.loads(text_data)
        except (ValueError, TypeError, RecursionError):
            logger.debug('Invalid JSON on socket for room %s', self.room_name)
            return
        if not isinstance(data, dict):
            return
        message_type = data.get('type', 'message')
        if not isinstance(message_type, str):
            return
        # Validate before dispatch: JSON arrays/objects must never reach string methods.
        if any(key in data and not valid_text(data[key])
               for key in ('message', 'question', 'topic')):
            return
        if not await self.ensure_authorized():
            return

        handlers = {
            'message': self.handle_chat_message,
            'webrtc_signal': self.handle_webrtc_signal,
            'call_join': self.handle_call_join,
            'call_leave': self.handle_call_leave,
            'call_present': self.handle_call_present,
            'call_hand': self.handle_call_hand,
            'typing': self.handle_typing,
            'delete_message': self.handle_delete_message,
            'edit_message': self.handle_edit_message,
            'react_message': self.handle_react_message,
            'pin_message': self.handle_pin_message,
            'create_poll': self.handle_create_poll,
            'vote_poll': self.handle_vote_poll,
            'close_poll': self.handle_close_poll,
            'set_topic': self.handle_set_topic,
            'call_state': self.handle_call_state,
            'call_reaction': self.handle_call_reaction,
            'create_game': self.handle_create_game,
            'play_game': self.handle_play_game,
            'board_open': self.handle_board_open,
            'board_close': self.handle_board_close,
            'board_stroke': self.handle_board_stroke,
            'board_undo': self.handle_board_undo,
            'board_clear': self.handle_board_clear,
        }
        handler = handlers.get(message_type)
        if handler is not None:
            try:
                await handler(data)
            except PostRefused as refusal:
                await self.send_error(str(refusal))

    async def handle_chat_message(self, data):
        message = (data.get('message') or '').strip()
        if not message:
            return
        if len(message) > MAX_MESSAGE_LENGTH:
            await self.send_error(f'Mesajul depășește {MAX_MESSAGE_LENGTH} de caractere.')
            return
        if await self.is_rate_limited():
            await self.send_error('Trimiți mesaje prea repede. Așteaptă o secundă.')
            return

        raw_reply = data.get('reply_to')
        reply_to_id = raw_reply if valid_id(raw_reply) else None
        await self.publish_message(await self.save_message(message, reply_to_id))

    async def publish_message(self, message):
        """Broadcast a stored message, then notify people who follow or were mentioned."""
        if message is None:
            return  # room vanished or access revoked mid-session
        await self.channel_layer.group_send(
            self.room_group_name,
            {'type': 'chat_message', 'data': await self.serialize(message)},
        )
        await database_sync_to_async(announce_message)(message.room, message)

    @database_sync_to_async
    def serialize(self, message):
        return serialize_message(message)

    # -- WebRTC mesh signalling (per-peer, identity stamped server-side) -----
    async def handle_webrtc_signal(self, data):
        """Relay one SDP/ICE message to a single target peer in the room."""
        to = data.get('to')
        kind = data.get('kind')
        payload = data.get('payload')
        if not isinstance(to, str) or not PEER_ID_RE.fullmatch(to) or to == self.peer_id:
            return
        if not self.in_call or not _peer_in_call(self.room_group_name, to):
            return
        if not isinstance(payload, dict):
            return
        if kind in ('offer', 'answer'):
            if payload.get('type') != kind or not valid_text(payload.get('sdp')):
                return
            payload = {'type': kind, 'sdp': payload['sdp']}
        elif kind == 'candidate':
            if not valid_text(payload.get('candidate')):
                return
            payload = {key: payload[key] for key in (
                'candidate', 'sdpMid', 'sdpMLineIndex', 'usernameFragment',
            ) if key in payload}
            if any(
                payload.get(key) is not None and not valid_text(payload[key])
                for key in ('sdpMid', 'usernameFragment')
            ):
                return
            index = payload.get('sdpMLineIndex')
            if index is not None and (type(index) is not int or not 0 <= index <= 65535):
                return
        else:
            return
        if await self.is_rate_limited('signal'):
            return  # drop silently; errors here would only add traffic
        await self.send_to_peer(to, {
            'type': 'webrtc_signal',
            'from_user': self.user.username,
            'from_peer': self.peer_id,
            'kind': kind,
            'payload': payload,
        })

    async def handle_call_join(self, data):
        # Announce to the room that we joined the video call. Members already in
        # the call answer with `call_present` so we know whom to offer to.
        if await self.is_rate_limited('call') or self.in_call:
            return
        try:
            await self.check_posting()
        except PostRefused as refusal:
            await self.send(text_data=json.dumps({
                'type': 'call_denied', 'error': str(refusal),
                'call_count': _call_count(self.room_group_name),
            }))
            return
        joined, count = _call_add(
            self.room_group_name, self.peer_id, settings.MAX_CALL_PARTICIPANTS,
        )
        if not joined:
            await self.send(text_data=json.dumps({
                'type': 'call_denied',
                'error': f'Apelul este plin (maxim {settings.MAX_CALL_PARTICIPANTS} participanți).',
                'call_count': count,
            }))
            return
        self.in_call = True
        # Ack directly to the joiner (the broadcast below skips its own peer).
        await self.send(text_data=json.dumps({'type': 'call_joined', 'call_count': count}))
        await self.channel_layer.group_send(
            self.room_group_name,
            {'type': 'call_join', 'username': self.user.username,
             'peer': self.peer_id, 'call_count': count},
        )
        if count == 1:
            await self.ring_other_participant()

    async def handle_call_leave(self, data):
        # Leaving frees a call slot even when other call actions exhausted their budget.
        if not self.in_call:
            return
        self.in_call = False
        _, count = _call_remove(self.room_group_name, self.peer_id)
        await self.channel_layer.group_send(
            self.room_group_name,
            {'type': 'call_leave', 'username': self.user.username,
             'peer': self.peer_id, 'call_count': count},
        )

    async def handle_call_present(self, data):
        # Targeted reply to a joiner: "I'm already in the call".
        if await self.is_rate_limited('call') or not self.in_call:
            return
        to = data.get('to')
        if (
            isinstance(to, str)
            and PEER_ID_RE.fullmatch(to)
            and to != self.peer_id
            and _peer_in_call(self.room_group_name, to)
        ):
            await self.send_to_peer(to, {
                'type': 'call_present',
                'username': self.user.username,
                'peer': self.peer_id,
            })

    async def handle_call_hand(self, data):
        """Broadcast hand-raise state while participating in a call."""
        if await self.is_rate_limited('call') or not self.in_call:
            return
        await self.channel_layer.group_send(
            self.room_group_name,
            {
                'type': 'call_hand',
                'username': self.user.username,
                'peer': self.peer_id,
                'raised': bool(data.get('raised')),
            },
        )

    async def handle_call_state(self, data):
        """Tell the call which of our tracks are live, so tiles show it immediately."""
        if not self.in_call or await self.is_rate_limited('call_state'):
            return
        await self.channel_layer.group_send(self.room_group_name, {
            'type': 'call_state', 'peer': self.peer_id,
            **{key: data.get(key) is True for key in ('audio', 'video', 'screen')},
        })

    async def handle_call_reaction(self, data):
        emoji = data.get('emoji')
        if (not self.in_call or not isinstance(emoji, str) or emoji not in ALLOWED_REACTIONS
                or await self.is_rate_limited('call_reaction')):
            return
        await self.channel_layer.group_send(self.room_group_name, {
            'type': 'call_reaction', 'peer': self.peer_id, 'emoji': emoji,
        })

    async def handle_create_game(self, data):
        kind = data.get('kind')
        if not isinstance(kind, str) or kind not in Game.Kind.values:
            return
        if await self.is_rate_limited('game') or await self.is_rate_limited():
            await self.send_error('Prea repede. Așteaptă câteva secunde.')
            return
        await self.publish_message(await self.create_game_db(kind))

    async def handle_play_game(self, data):
        if not valid_id(data.get('id')) or await self.is_rate_limited('game'):
            return
        game = await self.play_game_db(data['id'], data.get('cell'))
        if game is not None:
            await self.channel_layer.group_send(
                self.room_group_name, {'type': 'game_update', 'game': game})

    # -- shared whiteboard ---------------------------------------------------
    @property
    def board_group_name(self):
        return f'{self.room_group_name}.board'

    async def handle_board_open(self, data):
        if await self.is_rate_limited('board'):
            return
        if not self.board_open:
            self.board_open = True
            _board_viewers[self.room_id] += 1
            await self.channel_layer.group_add(self.board_group_name, self.channel_name)
        await self.send(text_data=json.dumps({
            'type': 'board', 'strokes': snapshot(self.room_id),
        }))

    async def handle_board_close(self, data):
        if not self.board_open:
            return
        self.board_open = False
        await self.channel_layer.group_discard(self.board_group_name, self.channel_name)
        _board_viewers[self.room_id] -= 1
        if _board_viewers[self.room_id] <= 0:
            del _board_viewers[self.room_id]
            clear_board(self.room_id)

    async def handle_board_stroke(self, data):
        stroke = parse_stroke(data)
        if not self.board_open or stroke is None or await self.is_rate_limited('board'):
            return
        await self.check_posting()
        stroke_id = secrets.token_hex(6)
        add_stroke(self.room_id, stroke_id, self.user.pk, stroke)
        color, width, points = stroke
        await self.channel_layer.group_send(self.board_group_name, {
            'type': 'board_event', 'payload': {
                'type': 'board_stroke', 'id': stroke_id, 'by': self.peer_id,
                'color': color, 'width': width, 'points': list(points),
            },
        })

    async def handle_board_undo(self, data):
        if not self.board_open or await self.is_rate_limited('board'):
            return
        stroke_id = undo_stroke(self.room_id, self.user.pk)
        if stroke_id is not None:
            await self.channel_layer.group_send(self.board_group_name, {
                'type': 'board_event', 'payload': {'type': 'board_undo', 'id': stroke_id},
            })

    async def handle_board_clear(self, data):
        if not self.board_open or await self.is_rate_limited('board'):
            return
        if not await self.may_clear_board():
            await self.send_error('Doar un moderator poate șterge toată tabla.')
            return
        clear_board(self.room_id)
        await self.channel_layer.group_send(self.board_group_name, {
            'type': 'board_event', 'payload': {'type': 'board_clear'},
        })

    async def board_event(self, event):
        await self.send(text_data=json.dumps(event['payload']))

    async def handle_delete_message(self, data):
        """Delete one of your own messages (hard delete) and tell the room."""
        if await self.is_rate_limited('delete'):
            return
        message_id = data.get('id')
        if not valid_id(message_id):
            return
        if await self.delete_own_message(message_id):
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'message_deleted', 'id': message_id},
            )

    async def handle_edit_message(self, data):
        """Edit one of your own messages and broadcast the updated content."""
        if await self.is_rate_limited('edit'):
            return
        message_id = data.get('id')
        new_content = (data.get('message') or '').strip()
        if not valid_id(message_id) or not new_content:
            return
        if len(new_content) > MAX_MESSAGE_LENGTH:
            await self.send_error(f'Mesajul depășește {MAX_MESSAGE_LENGTH} de caractere.')
            return
        edited_iso = await self.edit_own_message(message_id, new_content)
        if edited_iso:
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'message_edited',
                    'id': message_id,
                    'message': new_content,
                    'edited_iso': edited_iso,
                },
            )

    async def handle_react_message(self, data):
        """Toggle an emoji reaction on a message in the current room."""
        if await self.is_rate_limited('react'):
            return
        message_id = data.get('id')
        emoji = data.get('emoji')
        if not valid_id(message_id):
            return
        if not isinstance(emoji, str) or emoji not in ALLOWED_REACTIONS:
            return
        reactions = await self.toggle_reaction(message_id, emoji)
        if reactions is not None:
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'message_reactions',
                    'id': message_id,
                    'reactions': reactions,
                },
            )

    async def handle_pin_message(self, data):
        """Room owner (or staff): toggle pinned status of a message."""
        if await self.is_rate_limited('pin'):
            return
        message_id = data.get('id')
        if not valid_id(message_id):
            return
        result = await self.toggle_pin_message(message_id)
        if result is not None:
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'message_pinned', **result},
            )

    async def handle_create_poll(self, data):
        """Create an interactive live poll in the room."""
        if await self.is_rate_limited('poll'):
            return
        question = (data.get('question') or '').strip()
        raw_options = data.get('options')
        if not question or len(question) > 250 or not isinstance(raw_options, list):
            return
        if not 2 <= len(raw_options) <= 6:
            return
        cleaned = []
        seen = set()
        for opt in raw_options:
            if not valid_text(opt):
                continue
            t = opt.strip()[:120]
            if t and t.lower() not in seen:
                seen.add(t.lower())
                cleaned.append(t)
        if len(cleaned) < 2 or len(cleaned) > 6:
            await self.send_error('Sondajul trebuie să aibă între 2 și 6 opțiuni distincte.')
            return
        message = await self.create_poll_db(question, cleaned)
        if message is not None:
            await self.publish_message(message)
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'poll_update', 'poll': message.poll.serialize(), 'is_new': True},
            )

    async def handle_vote_poll(self, data):
        """Cast or switch your vote on an active poll in the room."""
        if await self.is_rate_limited('poll'):
            return
        poll_id = data.get('poll_id')
        option_id = data.get('option_id')
        if not valid_id(poll_id) or not valid_id(option_id):
            return
        poll_data = await self.vote_poll_db(poll_id, option_id)
        if poll_data is not None:
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'poll_update', 'poll': poll_data, 'is_new': False},
            )

    async def handle_close_poll(self, data):
        """Close an active poll (poll creator, room owner, or staff)."""
        if await self.is_rate_limited('poll'):
            return
        poll_id = data.get('poll_id')
        if not valid_id(poll_id):
            return
        poll_data = await self.close_poll_db(poll_id)
        if poll_data is not None:
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'poll_update', 'poll': poll_data, 'is_new': False},
            )

    async def handle_set_topic(self, data):
        """Room owner (or staff): update the room's live topic banner."""
        if await self.is_rate_limited('topic'):
            return
        topic = (data.get('topic') or '').strip()[:250]
        updated = await self.set_room_topic_db(topic)
        if updated is not None:
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'room_topic',
                    'topic': updated,
                    'updated_by': self.user.username,
                },
            )

    async def handle_typing(self, data):
        if await self.is_rate_limited('typing'):
            return
        await self.channel_layer.group_send(
            self.room_group_name,
            {
                'type': 'typing',
                'username': self.user.username,
                'is_typing': bool(data.get('is_typing')),
            },
        )

    # -- outbound (group -> socket) -----------------------------------------
    async def chat_message(self, event):
        await self.send(text_data=json.dumps({'type': 'message', **event['data']}))

    async def message_edited(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_edited',
            'id': event['id'],
            'message': event['message'],
            'edited': True,
            'edited_iso': event['edited_iso'],
        }))

    async def message_reactions(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_reactions',
            'id': event['id'],
            'reactions': event['reactions'],
        }))

    async def message_pinned(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_pinned',
            'id': event['id'],
            'is_pinned': event['is_pinned'],
            'username': event['username'],
            'message': event['message'],
            'pinned_by': event['pinned_by'],
        }))

    async def member_kicked(self, event):
        if self.user.username == event['username']:
            await self.send(text_data=json.dumps({
                'type': 'member_kicked',
                'error': event.get('error', 'Ai fost eliminat din această cameră de proprietar.'),
            }))
            self._access_revoked = True
            await self.close(code=4403)
        else:
            await self.send(text_data=json.dumps({
                'type': 'user_leave',
                'username': event['username'],
                'message': f"{event['username']} a fost eliminat din cameră",
            }))

    async def user_join(self, event):
        await self.send(text_data=json.dumps({
            'type': 'user_join',
            'username': event['username'],
            'message': f"{event['username']} s-a alăturat conversației",
        }))

    async def user_leave(self, event):
        await self.send(text_data=json.dumps({
            'type': 'user_leave',
            'username': event['username'],
            'message': f"{event['username']} a părăsit conversația",
        }))

    async def message_deleted(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_deleted',
            'id': event['id'],
        }))

    async def room_deleted(self, event):
        # Sent by the owner's HTTP delete view; clients navigate away.
        await self.send(text_data=json.dumps({'type': 'room_deleted'}))
        self._access_revoked = True
        await self.close(code=4404)

    async def room_access_changed(self, event):
        await self.send(text_data=json.dumps({
            'type': 'room_updated',
            'is_private': event['is_private'],
            'description': event['description'],
            'topic': event['topic'],
        }))

    async def roles_changed(self, event):
        await self.send(text_data=json.dumps({'type': 'roles_changed'}))

    async def block_changed(self, event):
        await self.send(text_data=json.dumps({
            'type': 'block_changed', 'username': event['username'], 'blocked': event['blocked'],
        }))

    async def typing(self, event):
        if event['username'] == self.user.username:
            return  # don't echo my own typing state back to me
        await self.send(text_data=json.dumps({
            'type': 'typing',
            'username': event['username'],
            'is_typing': event['is_typing'],
        }))

    async def webrtc_signal(self, event):
        # A queued signal must not survive either peer leaving the call.
        if not self.in_call or not _peer_in_call(self.room_group_name, event['from_peer']):
            return
        await self.send(text_data=json.dumps({
            'type': 'webrtc_signal',
            'from_user': event['from_user'],
            'from_peer': event['from_peer'],
            'kind': event['kind'],
            'payload': event['payload'],
        }))

    async def call_join(self, event):
        if event['peer'] != self.peer_id:
            await self.send(text_data=json.dumps({
                'type': 'call_join', 'username': event['username'],
                'peer': event['peer'], 'call_count': event['call_count'],
            }))

    async def call_leave(self, event):
        # The departing tab also needs the updated occupancy badge.
        await self.send(text_data=json.dumps({
            'type': 'call_leave', 'username': event['username'],
            'peer': event['peer'], 'call_count': event['call_count'],
        }))

    async def call_present(self, event):
        if not self.in_call or not _peer_in_call(self.room_group_name, event['peer']):
            return
        await self.send(text_data=json.dumps({
            'type': 'call_present', 'username': event['username'],
            'peer': event['peer'],
        }))

    async def call_hand(self, event):
        await self.send(text_data=json.dumps({
            'type': 'call_hand',
            'username': event['username'],
            'peer': event['peer'],
            'raised': event['raised'],
        }))

    async def call_state(self, event):
        await self.send(text_data=json.dumps(event))

    async def call_reaction(self, event):
        await self.send(text_data=json.dumps(event))

    async def game_update(self, event):
        await self.send(text_data=json.dumps(event))

    async def read_receipt(self, event):
        if event['username'] != self.user.username:
            await self.send(text_data=json.dumps(event))

    async def member_muted(self, event):
        if event['username'] != self.user.username:
            return
        await self.send_error('Un moderator ți-a oprit mesajele în această cameră.')
        if self.in_call:
            await self.handle_call_leave({})
            await self.send(text_data=json.dumps({
                'type': 'call_denied', 'error': 'Un moderator te-a scos din apel.',
                'call_count': _call_count(self.room_group_name),
            }))

    async def poll_update(self, event):
        await self.send(text_data=json.dumps({
            'type': 'poll_update',
            'poll': event['poll'],
            'is_new': event['is_new'],
        }))

    async def room_topic(self, event):
        await self.send(text_data=json.dumps({
            'type': 'room_topic',
            'topic': event['topic'],
            'updated_by': event['updated_by'],
        }))

    # -- helpers ------------------------------------------------------------
    async def send_to_peer(self, peer_id, message):
        await self.channel_layer.group_send(
            _peer_group(self.room_group_name, peer_id), message,
        )

    async def send_error(self, message):
        await self.send(text_data=json.dumps({'type': 'error', 'error': message}))

    async def account_rate_limited(self, bucket, limit, window):
        key = f'ws-rl:{self.user.pk}:{bucket}'
        return await sync_to_async(bump_rate)(key, int(window)) > limit

    async def is_rate_limited(self, bucket='chat'):
        limit, window = RATE_LIMITS[bucket]
        times = self._buckets.setdefault(bucket, deque())
        now = time.monotonic()
        window_start = now - window
        while times and times[0] < window_start:
            times.popleft()
        if len(times) >= limit:
            return True
        times.append(now)
        return await self.account_rate_limited(bucket, limit, window)

    @database_sync_to_async
    def room_access(self):
        user = get_user_model().objects.select_related('profile').filter(
            pk=self.user.pk, is_active=True).first()
        self.identity = person(user) if user is not None else {}
        return self.check_room(user)

    def check_room(self, user):
        """None: room missing. False: private, not a member. True: welcome."""
        if user is None or user.username != self.user.username:
            return False
        self.user = user
        rooms = ChatRoom.objects.all()
        if self.room_id is None:
            room = rooms.filter(name=self.room_name).first()
        else:
            room = rooms.filter(pk=self.room_id).first()
        if room is None:
            return None
        if not room.can_access(user):
            return False
        self.room_id = room.pk
        return True

    @database_sync_to_async
    def delete_own_message(self, message_id):
        room = ChatRoom.objects.filter(pk=self.room_id).first()
        if room is None or not room.can_access(self.user):
            return False
        messages = Message.objects.filter(id=message_id, room=room)
        if not room.can_moderate(self.user):
            messages = messages.filter(user=self.user)
        message = messages.select_related('user').first()
        if message is None:
            return False
        if message.user_id != self.user.pk:
            log_moderation(room, self.user, f'a șters un mesaj scris de {message.user.username}')
        message.delete()
        return True

    @database_sync_to_async
    def edit_own_message(self, message_id, new_content):
        msg = Message.objects.filter(
            id=message_id, user=self.user, room_id=self.room_id, kind__in=Message.EDITABLE_KINDS,
        ).select_related('room').first()
        if msg is None or not msg.room.can_access(self.user):
            return None
        msg.room.check_can_post(self.user)
        now = timezone.now()
        msg.content = new_content
        msg.edited_at = now
        msg.save(update_fields=['content', 'edited_at'])
        return timezone.localtime(now).isoformat()

    @database_sync_to_async
    def toggle_reaction(self, message_id, emoji):
        msg = (
            Message.objects
            .filter(id=message_id, room_id=self.room_id)
            .select_related('room')
            .first()
        )
        if msg is None or not msg.room.can_access(self.user):
            return None
        msg.room.check_can_post(self.user)
        deleted, _ = MessageReaction.objects.filter(
            message=msg, user=self.user, emoji=emoji,
        ).delete()
        if not deleted:
            MessageReaction.objects.get_or_create(message=msg, user=self.user, emoji=emoji)
        # Re-read reactions with users to serialize the updated list.
        msg_with_reactions = (
            Message.objects.filter(pk=msg.pk)
            .prefetch_related('reactions__user')
            .first()
        )
        return msg_with_reactions.serialize_reactions() if msg_with_reactions else []

    @database_sync_to_async
    def toggle_pin_message(self, message_id):
        msg = (
            Message.objects
            .filter(id=message_id, room_id=self.room_id)
            .select_related('room', 'user')
            .first()
        )
        if msg is None:
            return None
        # Either person may pin in a direct conversation.
        if not msg.room.is_direct and not msg.room.can_moderate(self.user):
            return None
        msg.is_pinned = not msg.is_pinned
        msg.save(update_fields=['is_pinned'])
        return {
            'id': msg.id,
            'is_pinned': msg.is_pinned,
            'username': msg.user.username,
            'message': msg.summary(180),
            'pinned_by': self.user.username,
        }

    def postable_room(self):
        """The room if this account may still write in it; None if it lost access."""
        room = ChatRoom.objects.select_related(
            'dm_user_low', 'dm_user_high').filter(pk=self.room_id).first()
        if room is None or not room.can_access(self.user):
            return None
        room.check_can_post(self.user)
        return room

    @database_sync_to_async
    def check_posting(self):
        self.postable_room()

    @database_sync_to_async
    def ring_other_participant(self):
        room = ChatRoom.objects.select_related(
            'dm_user_low', 'dm_user_high').filter(pk=self.room_id).first()
        if room is not None and room.is_direct:
            announce_call(room, self.user)

    @database_sync_to_async
    def may_clear_board(self):
        room = ChatRoom.objects.filter(pk=self.room_id).first()
        return room is not None and (room.is_direct or room.can_moderate(self.user))

    @staticmethod
    def reload_message(room, message):
        message = room_messages(room).get(pk=message.pk)
        message.room = room
        return message

    @database_sync_to_async
    def save_message(self, text, reply_to_id=None):
        room = self.postable_room()
        if room is None:
            return None
        check_slow_mode(room, self.user)
        parent = None
        if reply_to_id is not None:
            parent = Message.objects.filter(id=reply_to_id, room=room).first()
        generated = run_command(text)
        message = Message.objects.create(
            room=room, user=self.user, content=generated or text, reply_to=parent,
            kind=Message.Kind.ROLL if generated else Message.Kind.TEXT,
        )
        return self.reload_message(room, message)

    @database_sync_to_async
    def create_game_db(self, kind):
        room = self.postable_room()
        if room is None:
            return None
        return self.reload_message(room, create_game(room, self.user, kind))

    @database_sync_to_async
    def play_game_db(self, game_id, cell):
        room = self.postable_room()
        game = play(room, self.user, game_id, cell) if room is not None else None
        return serialize_game(game) if game is not None else None

    @database_sync_to_async
    def create_poll_db(self, question, options):
        room = self.postable_room()
        if room is None:
            return None
        with transaction.atomic():
            message = Message.objects.create(
                room=room, user=self.user, kind=Message.Kind.POLL, content=question,
            )
            poll = Poll.objects.create(
                room=room, creator=self.user, question=question, message=message,
            )
            PollOption.objects.bulk_create([
                PollOption(poll=poll, text=opt_text) for opt_text in options
            ])
        return self.reload_message(room, message)

    @database_sync_to_async
    def vote_poll_db(self, poll_id, option_id):
        poll = (
            Poll.objects.filter(id=poll_id, room_id=self.room_id)
            .select_related('room', 'creator')
            .first()
        )
        if poll is None or poll.is_closed or not poll.room.can_access(self.user):
            return None
        poll.room.check_can_post(self.user)
        option = PollOption.objects.filter(id=option_id, poll=poll).first()
        if option is None:
            return None
        existing = PollVote.objects.filter(poll=poll, user=self.user).first()
        if existing and existing.option_id == option.id:
            existing.delete()
        else:
            PollVote.objects.update_or_create(
                poll=poll, user=self.user, defaults={'option': option},
            )
        poll_full = (
            Poll.objects.filter(pk=poll.pk)
            .select_related('creator')
            .prefetch_related('options__votes__user')
            .first()
        )
        return poll_full.serialize() if poll_full else None

    @database_sync_to_async
    def close_poll_db(self, poll_id):
        poll = (
            Poll.objects.filter(id=poll_id, room_id=self.room_id)
            .select_related('room', 'creator')
            .first()
        )
        if poll is None:
            return None
        if poll.creator_id != self.user.id and not poll.room.can_moderate(self.user):
            return None
        poll.is_closed = True
        poll.save(update_fields=['is_closed'])
        poll_full = (
            Poll.objects.filter(pk=poll.pk)
            .select_related('creator')
            .prefetch_related('options__votes__user')
            .first()
        )
        return poll_full.serialize() if poll_full else None

    @database_sync_to_async
    def set_room_topic_db(self, topic):
        room = ChatRoom.objects.filter(pk=self.room_id).first()
        if room is None:
            return None
        if not room.can_moderate(self.user):
            return None
        room.topic = topic
        room.save(update_fields=['topic'])
        return room.topic

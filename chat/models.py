import secrets

from django.db import models
from django.core.exceptions import ValidationError
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.utils import timezone

ALLOWED_REACTIONS = ('👍', '❤️', '😂', '🔥', '😮', '😢', '🎉', '💯', '👏', '🙏', '👀', '🤝')


def new_file_key():
    return secrets.token_hex(16)


class RoomCategory(models.TextChoices):
    GENERAL = 'general', 'Generale'
    FRIENDS = 'prietenie', 'Prietenie'
    GAMES = 'jocuri', 'Jocuri'
    MUSIC = 'muzica', 'Muzică'
    FILM = 'filme', 'Filme și seriale'
    TECH = 'tehnologie', 'Tehnologie'
    SPORT = 'sport', 'Sport'
    STUDY = 'invatare', 'Învățare'
    CITY = 'orase', 'Orașe'


class PostRefused(Exception):
    """The account may read the room but not contribute to it; the text is shown to the user."""


class ChatRoomQuerySet(models.QuerySet):
    def visible_to(self, user):
        """The single definition of who may open a room."""
        if not user.is_authenticated:
            return self.filter(is_private=False)
        # Subqueries instead of a join: membership must not multiply rows in aggregates.
        joined = ChatRoom.members.through.objects.filter(user=user).values('chatroom')
        banned = RoomSanction.objects.active().filter(
            user=user, kind=RoomSanction.Kind.BAN,
        ).values('room')
        regular = models.Q(dm_user_low__isnull=True) & (
            models.Q(owner=user)
            | ((models.Q(is_private=False) | models.Q(pk__in=joined)) & ~models.Q(pk__in=banned))
        )
        direct = models.Q(dm_user_low=user) | models.Q(dm_user_high=user)
        return self.filter(regular | direct)


class ChatRoom(models.Model):
    objects = ChatRoomQuerySet.as_manager()

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    topic = models.CharField(max_length=250, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Rooms created before ownership existed have owner=None (nobody can
    # delete them except via the admin, same as before).
    owner = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='owned_rooms',
    )
    category = models.CharField(
        max_length=16, choices=RoomCategory.choices, default=RoomCategory.GENERAL, db_index=True,
    )
    is_private = models.BooleanField(default=False)
    members = models.ManyToManyField(User, blank=True, related_name='joined_rooms')
    # Moderators keep order in a group room; only the owner appoints them.
    moderators = models.ManyToManyField(User, blank=True, related_name='moderated_rooms')
    # Seconds a participant waits between messages; moderators are exempt.
    slow_mode = models.PositiveSmallIntegerField(default=0)
    # Incrementing invite_version invalidates all previously minted invite links.
    invite_version = models.PositiveIntegerField(default=1)

    # A DM's identity and audience are stored independently of its public name.
    dm_user_low = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.CASCADE, related_name='+',
    )
    dm_user_high = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.CASCADE, related_name='+',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['dm_user_low', 'dm_user_high'], name='chat_unique_dm_pair',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(dm_user_low__isnull=True, dm_user_high__isnull=True)
                    | models.Q(
                        dm_user_low__isnull=False, dm_user_high__isnull=False,
                        dm_user_low__lt=models.F('dm_user_high'), is_private=True,
                    )
                ),
                name='chat_dm_private_ordered_pair',
            ),
        ]

    @property
    def is_direct(self):
        return self.dm_user_low_id is not None

    def display_name_for(self, user):
        if not self.is_direct:
            return self.name
        other = self.dm_user_high if self.dm_user_low_id == user.pk else self.dm_user_low
        return f'cu {other.username}'

    def can_access(self, user):
        return ChatRoom.objects.visible_to(user).filter(pk=self.pk).exists()

    def can_moderate(self, user):
        """Direct conversations have no moderators, not even staff."""
        if self.is_direct or not user.is_authenticated:
            return False
        return (
            user.pk == self.owner_id or user.is_staff
            or self.moderators.filter(pk=user.pk).exists()
        )

    def other_participant(self, user):
        return self.dm_user_high if self.dm_user_low_id == user.pk else self.dm_user_low

    def check_can_post(self, user):
        """Raise PostRefused for muted members and blocked direct conversations."""
        if self.is_direct:
            pair = (self.dm_user_low_id, self.dm_user_high_id)
            if UserBlock.objects.filter(blocker__in=pair, blocked__in=pair).exists():
                raise PostRefused('Nu mai poți scrie în această conversație.')
            return
        mute = self.sanctions.active().filter(user=user, kind=RoomSanction.Kind.MUTE).first()
        if mute is not None and user.pk != self.owner_id:
            until = timezone.localtime(mute.until).strftime('%d.%m, %H:%M') if mute.until else ''
            raise PostRefused(
                f'Nu poți scrie în această cameră până la {until}.' if until
                else 'Nu mai poți scrie în această cameră.'
            )

    def __str__(self):
        return self.name


class RoomPreference(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='room_preferences')
    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name='preferences')
    is_favorite = models.BooleanField(default=False)
    last_read_id = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'room'], name='chat_unique_room_preference'),
        ]


class Message(models.Model):
    class Kind(models.TextChoices):
        TEXT = 'text', 'Text'
        ROLL = 'roll', 'Rezultat generat de server'
        POLL = 'poll', 'Sondaj'
        GAME = 'game', 'Joc'
        IMAGE = 'image', 'Imagine'
        VOICE = 'voice', 'Mesaj vocal'

    # Kinds whose text belongs to the author; server results must stay as issued.
    EDITABLE_KINDS = (Kind.TEXT, Kind.IMAGE)

    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name='messages')
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.TEXT)
    content = models.TextField(blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    is_pinned = models.BooleanField(default=False)
    reply_to = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='replies',
    )

    class Meta:
        # Pagination is keyed on id (monotonic with auto_now_add timestamps,
        # and unambiguous where same-moment timestamps would tie).
        ordering = ['id']
        indexes = [
            models.Index(fields=['room', '-id'], name='chat_msg_room_newest'),
        ]

    def clean(self):
        if self.reply_to_id and self.reply_to.room_id != self.room_id:
            raise ValidationError({'reply_to': 'Reply must reference a message in the same room.'})

    def serialize_reply(self):
        if not self.reply_to_id or not self.reply_to or self.reply_to.room_id != self.room_id:
            return None
        return {
            'id': self.reply_to.id,
            'username': self.reply_to.user.username,
            'message': self.reply_to.summary(120),
        }

    def summary(self, length):
        labels = {self.Kind.IMAGE: 'Imagine', self.Kind.VOICE: 'Mesaj vocal'}
        return (self.content or labels.get(self.kind, ''))[:length]

    def serialize_reactions(self):
        grouped = {}
        for r in self.reactions.all():
            users = grouped.setdefault(r.emoji, [])
            users.append(r.user.username)
        return [
            {'emoji': emoji, 'count': len(users), 'users': sorted(users)}
            for emoji, users in grouped.items()
        ]

    def __str__(self):
        return f'{self.user.username}: {self.content[:50]}'


class SavedMessage(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='saved_messages')
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='bookmarks')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['user', 'message'], name='chat_unique_saved_message'),
        ]


class MessageReport(models.Model):
    class Category(models.TextChoices):
        SPAM = 'spam', 'Spam'
        HARASSMENT = 'harassment', 'Hărțuire'
        THREAT = 'threat', 'Amenințare'
        OTHER = 'other', 'Alt motiv'

    reporter = models.ForeignKey(User, on_delete=models.CASCADE, related_name='message_reports')
    room = models.ForeignKey(ChatRoom, null=True, on_delete=models.SET_NULL, related_name='reports')
    message = models.ForeignKey(
        Message, null=True, on_delete=models.SET_NULL, related_name='reports',
    )
    category = models.CharField(max_length=16, choices=Category.choices)
    details = models.CharField(max_length=300, blank=True)
    # Evidence survives when the author deletes the message, or an owner the whole room.
    reported_user = models.ForeignKey(
        User, null=True, on_delete=models.SET_NULL, related_name='reports_received',
    )
    reported_username = models.CharField(max_length=150, blank=True)
    room_name = models.CharField(max_length=100, blank=True)
    message_text = models.TextField(blank=True)
    attachment_key = models.CharField(max_length=32, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['reporter', 'message'], name='chat_unique_message_report',
            ),
        ]


class MessageReaction(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='reactions')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='message_reactions')
    emoji = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user', 'emoji'],
                name='chat_unique_msg_user_reaction',
            ),
        ]

    def __str__(self):
        return f'{self.user.username} {self.emoji} on #{self.message_id}'


class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    bio = models.CharField(max_length=300, blank=True)
    status_emoji = models.CharField(max_length=16, blank=True)
    status_text = models.CharField(max_length=80, blank=True)
    avatar_color = models.CharField(max_length=7, blank=True)
    avatar_key = models.CharField(max_length=32, blank=True, db_index=True)
    allow_new_direct_messages = models.BooleanField(default=True)
    send_read_receipts = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Profil {self.user.username}'


class Poll(models.Model):
    # Polls created before they became part of the timeline have no message.
    message = models.OneToOneField(
        Message, null=True, blank=True, on_delete=models.CASCADE, related_name='poll',
    )
    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name='polls')
    creator = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_polls')
    question = models.CharField(max_length=250)
    is_closed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-id']

    def serialize(self):
        options_out = []
        total_votes = 0
        for opt in self.options.all():
            voters = sorted(v.user.username for v in opt.votes.all())
            count = len(voters)
            total_votes += count
            options_out.append({
                'id': opt.id,
                'text': opt.text,
                'count': count,
                'voters': voters,
            })
        return {
            'id': self.id,
            'question': self.question,
            'creator': self.creator.username,
            'is_closed': self.is_closed,
            'total_votes': total_votes,
            'options': options_out,
        }

    def __str__(self):
        return f'Poll #{self.id}: {self.question[:50]}'


class PollOption(models.Model):
    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name='options')
    text = models.CharField(max_length=120)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.text


class PollVote(models.Model):
    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name='votes')
    option = models.ForeignKey(PollOption, on_delete=models.CASCADE, related_name='votes')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='poll_votes')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['poll', 'user'],
                name='chat_unique_poll_user_vote',
            ),
        ]

    def __str__(self):
        return f'{self.user.username} -> {self.option_id} (poll {self.poll_id})'


class TwoFactor(models.Model):
    """A TOTP second factor. It protects the login only once ``confirmed_at`` is set."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='two_factor')
    encrypted_secret = models.CharField(max_length=255)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The newest accepted time step; an observed code must not be usable twice.
    last_step = models.PositiveBigIntegerField(default=0)

    def __str__(self):
        return f'2FA {self.user.username}'


class RecoveryCode(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='recovery_codes')
    code_hash = models.CharField(max_length=64)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'code_hash'], name='chat_unique_recovery_code'),
        ]


class DeviceSession(models.Model):
    """Describes a login so its owner can recognise and revoke it.

    The row follows the Django session: logout and expiry cleanup remove both.
    """

    session = models.OneToOneField(
        Session, primary_key=True, on_delete=models.CASCADE, related_name='device',
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='device_sessions')
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField()

    class Meta:
        ordering = ['-last_seen']


class RoomSanctionQuerySet(models.QuerySet):
    def active(self):
        return self.filter(models.Q(until__isnull=True) | models.Q(until__gt=timezone.now()))


class RoomSanction(models.Model):
    class Kind(models.TextChoices):
        MUTE = 'mute', 'Fără drept de a scrie'
        BAN = 'ban', 'Fără acces'

    objects = RoomSanctionQuerySet.as_manager()

    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name='sanctions')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='room_sanctions')
    kind = models.CharField(max_length=8, choices=Kind.choices)
    until = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['room', 'user', 'kind'], name='chat_unique_room_sanction',
            ),
        ]


class ModerationEntry(models.Model):
    """What moderators did, visible to the other moderators of the room."""

    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name='moderation_log')
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    summary = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-pk']


class UserBlock(models.Model):
    blocker = models.ForeignKey(User, on_delete=models.CASCADE, related_name='blocks')
    blocked = models.ForeignKey(User, on_delete=models.CASCADE, related_name='blocked_by')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['blocker', 'blocked'], name='chat_unique_block'),
        ]


class Attachment(models.Model):
    """One processed file per message. The random key names the file and its URL."""

    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name='attachment')
    uploader = models.ForeignKey(User, on_delete=models.CASCADE, related_name='attachments')
    key = models.CharField(max_length=32, unique=True, default=new_file_key)
    content_type = models.CharField(max_length=32)
    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField(null=True)
    height = models.PositiveIntegerField(null=True)
    duration = models.PositiveSmallIntegerField(null=True)

    @property
    def path(self):
        return f'attachments/{self.key[:2]}/{self.key}'

    def serialize(self):
        return {
            'url': f'/files/{self.key}/', 'type': self.content_type, 'size': self.size,
            'width': self.width, 'height': self.height, 'duration': self.duration,
        }


class Notification(models.Model):
    """An inbox entry. Direct messages use unread counters instead."""

    class Kind(models.TextChoices):
        MENTION = 'mention', 'te-a menționat'
        REPLY = 'reply', 'ți-a răspuns'

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='notifications')
    kind = models.CharField(max_length=8, choices=Kind.choices)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-pk']
        constraints = [
            models.UniqueConstraint(fields=['user', 'message'], name='chat_unique_notification'),
        ]


class Game(models.Model):
    """A turn-based board game played inside a room; the server owns the rules."""

    class Kind(models.TextChoices):
        XO = 'xo', 'X și 0'
        FOUR = 'four', '4 în linie'

    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name='game')
    kind = models.CharField(max_length=8, choices=Kind.choices)
    host = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    guest = models.ForeignKey(User, null=True, on_delete=models.CASCADE, related_name='+')
    # One character per cell: '.', '1' (host) or '2' (guest).
    board = models.CharField(max_length=42)
    turn = models.PositiveSmallIntegerField(default=1)
    # 0 while open, 1 or 2 for the winner, 3 for a draw.
    result = models.PositiveSmallIntegerField(default=0)

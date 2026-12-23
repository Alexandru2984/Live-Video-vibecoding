"""Room lists: the public directory, categories, the sidebar and the quick switcher."""

from django.db.models import (
    BigIntegerField, Case, Count, Exists, F, IntegerField, OuterRef, Q, Subquery, Value, When,
)
from django.db.models.functions import Coalesce

from .models import ChatRoom, Message, RoomPreference

SIDEBAR_LIMIT = 40


def with_activity(rooms, user):
    """Annotate counters with correlated subqueries, which use the (room, -id) index."""
    messages = Message.objects.filter(room=OuterRef('pk')).order_by()
    rooms = rooms.annotate(
        message_count=Coalesce(Subquery(
            messages.values('room').annotate(total=Count('pk')).values('total'),
            output_field=IntegerField(),
        ), Value(0)),
        last_activity=Subquery(
            Message.objects.filter(room=OuterRef('pk')).order_by('-id').values('timestamp')[:1]),
    )
    if not user.is_authenticated:
        return rooms
    preferences = RoomPreference.objects.filter(user=user, room=OuterRef('pk'))
    unread = messages.filter(id__gt=OuterRef('last_read_id')).exclude(user=user)
    return rooms.annotate(
        is_favorite=Exists(preferences.filter(is_favorite=True)),
        has_preference=Exists(preferences),
        last_read_id=Coalesce(
            Subquery(preferences.values('last_read_id')[:1]), Value(0),
            output_field=BigIntegerField(),
        ),
    ).annotate(
        # Only followed rooms have unread messages; a public room never opened has none.
        unread_count=Case(
            When(Q(has_preference=True) | Q(dm_user_low__isnull=False), then=Coalesce(Subquery(
                unread.values('room').annotate(total=Count('pk')).values('total'),
                output_field=IntegerField(),
            ), Value(0))),
            default=Value(0), output_field=IntegerField(),
        ),
    )


def search_rooms(rooms, query):
    return rooms.filter(
        Q(name__icontains=query) | Q(description__icontains=query) | Q(topic__icontains=query)
        | Q(dm_user_low__username__icontains=query) | Q(dm_user_high__username__icontains=query)
    )


def own_rooms(user):
    """Rooms the account has a relation with, newest conversation first."""
    joined = ChatRoom.members.through.objects.filter(user=user).values('chatroom')
    rooms = ChatRoom.objects.visible_to(user).filter(
        Q(owner=user) | Q(pk__in=joined) | Q(preferences__user=user)
        | Q(dm_user_low__isnull=False)
    )
    # The preference join is limited to this user, so it cannot duplicate a room, but the
    # OR above still needs distinct rows for rooms other people have opened.
    ids = rooms.values('pk')
    rooms = with_activity(ChatRoom.objects.filter(pk__in=ids), user).select_related(
        'dm_user_low__profile', 'dm_user_high__profile',
    ).order_by('-is_favorite', F('last_activity').desc(nulls_last=True), '-pk')
    return rooms[:SIDEBAR_LIMIT]

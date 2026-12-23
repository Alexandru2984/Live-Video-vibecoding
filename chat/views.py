import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

import segno
from django.conf import settings
from django.contrib import messages as flash
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.contrib.staticfiles import finders
from django.core import signing
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import connections
from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_http_methods, require_safe

from .consumers import _call_count, _presence_list
from .directory import own_rooms, search_rooms, with_activity
from .groups import notify_room, room_group_name
from .moderation import DURATIONS, SLOW_MODE_CHOICES, log_moderation
from .models import (
    ALLOWED_REACTIONS, Attachment, ChatRoom, Message, MessageReport, Notification, RoomCategory,
    RoomPreference, RoomSanction, SavedMessage, UserBlock, UserProfile,
)
from .security import bump_rate as _bump_rate, parse_id, valid_text
from .serializers import person, room_messages as room_messages_for, serialize_message

logger = logging.getLogger(__name__)


# How many messages a history page returns.
HISTORY_PAGE_SIZE = 30

# Signed invite links for private rooms.
INVITE_SALT = 'chat.room-invite'
INVITE_MAX_AGE = 7 * 24 * 3600  # seconds

# Strict ASCII room name pattern (prevents Unicode homograph spoofing).
ROOM_NAME_RE = re.compile(r'^[A-Za-z0-9_]+$')


def index(request, category=None):
    """Server-filtered room directory with per-account favorites and unread counts."""
    rooms = with_activity(ChatRoom.objects.visible_to(request.user), request.user)
    query = request.GET.get('q', '').strip()[:100]
    kind = request.GET.get('kind', 'all')
    if category is not None:
        if category not in RoomCategory.values:
            raise Http404
        rooms = rooms.filter(category=category, dm_user_low__isnull=True)
    if query:
        rooms = search_rooms(rooms, query)
    filters = {'all': Q()}
    order = [F('last_activity').desc(nulls_last=True), '-created_at', '-pk']
    if request.user.is_authenticated:
        filters.update({
            'public': Q(is_private=False),
            'private': Q(is_private=True, dm_user_low__isnull=True),
            'mine': Q(owner=request.user, dm_user_low__isnull=True),
            'direct': Q(dm_user_low__isnull=False),
            'favorites': Q(is_favorite=True), 'unread': Q(unread_count__gt=0),
        })
        order.insert(0, '-is_favorite')
    if kind not in filters:
        kind = 'all'
    rooms = rooms.filter(filters[kind]).select_related(
        'owner', 'dm_user_low__profile', 'dm_user_high__profile').order_by(*order)
    page = Paginator(rooms, 24).get_page(request.GET.get('page'))
    for r in page.object_list:
        r.display_name = r.display_name_for(request.user)
        r.online_count = len(_presence_list(room_group_name(r.pk)))
        r.call_count = _call_count(room_group_name(r.pk))
        if r.is_direct:
            r.other = r.other_participant(request.user)
    return render(request, 'chat/index.html', {
        'rooms': page.object_list, 'page': page, 'query': query, 'kind': kind,
        'pager_prefix': ''.join(
            f'{urlencode({key: value})}&' for key, value, default in (
                ('kind', kind, 'all'), ('q', query, '')) if value != default),
        'category': category,
        'category_label': RoomCategory(category).label if category else '',
        'categories': RoomCategory.choices,
        'people_online': sum(r.online_count for r in page.object_list),
        'registration_open': settings.ALLOW_REGISTRATION,
        'room_filters': [(key, label) for key, label in (
            ('all', 'Toate'), ('favorites', 'Favorite'), ('unread', 'Necitite'),
            ('public', 'Publice'), ('private', 'Private'), ('direct', 'Mesaje directe'),
            ('mine', 'Create de mine'),
        ) if key in filters],
    })


@login_required
@require_safe
def quick_rooms(request):
    """Rooms for the keyboard switcher."""
    if _bump_rate(f'quick-rooms:{request.user.pk}', 60) > 120:
        return JsonResponse({'error': 'Prea multe căutări.'}, status=429)
    query = request.GET.get('q', '').strip()[:100]
    rooms = ChatRoom.objects.visible_to(request.user).select_related('dm_user_low', 'dm_user_high')
    rooms = search_rooms(rooms, query).order_by('-pk') if query else own_rooms(request.user)
    return JsonResponse({'rooms': [
        {'name': room.name, 'title': room.display_name_for(request.user),
         'direct': room.is_direct, 'private': room.is_private,
         'url': reverse('chat:room', args=[room.name])}
        for room in rooms[:12]
    ]})


@login_required
@require_safe
def activity(request):
    """Mentions and replies; opening the page marks the listed ones as read."""
    entries = Notification.objects.filter(
        user=request.user, message__room__in=ChatRoom.objects.visible_to(request.user),
    ).select_related('message__user__profile', 'message__room')
    page = Paginator(entries, 30).get_page(request.GET.get('page'))
    entries = list(page.object_list)
    for entry in entries:
        entry.text = entry.message.summary(240)
        entry.is_new = entry.read_at is None
    # Also clears entries of rooms the account can no longer open, which are never listed.
    Notification.objects.filter(user=request.user, read_at__isnull=True).filter(
        Q(pk__in=[entry.pk for entry in entries])
        | ~Q(message__room__in=ChatRoom.objects.visible_to(request.user))
    ).update(read_at=timezone.now())
    return render(request, 'chat/activity.html', {'entries': entries, 'page': page})


@login_required
@require_http_methods(['POST'])
def room_favorite(request, room_name):
    chat_room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    if _bump_rate(f'room-favorite:{request.user.pk}', 60) > 60:
        return JsonResponse({'error': 'Prea multe modificări.'}, status=429)
    favorite = request.POST.get('favorite')
    if favorite not in ('true', 'false'):
        return JsonResponse({'error': 'invalid favorite'}, status=400)
    RoomPreference.objects.update_or_create(
        user=request.user, room=chat_room, defaults={'is_favorite': favorite == 'true'},
    )
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'is_favorite': favorite == 'true'})
    return redirect('chat:index')


@login_required
@require_http_methods(['POST'])
def room_read(request, room_name):
    chat_room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    if _bump_rate(f'room-read:{request.user.pk}', 60) > 120:
        return JsonResponse({'error': 'Prea multe solicitări.'}, status=429)
    raw_id = request.POST.get('id')
    message_id = 0 if raw_id == '0' else parse_id(raw_id)
    if message_id is None or (message_id and not chat_room.messages.filter(pk=message_id).exists()):
        return JsonResponse({'error': 'invalid message'}, status=400)
    preference, _ = RoomPreference.objects.get_or_create(user=request.user, room=chat_room)
    advanced = RoomPreference.objects.filter(
        pk=preference.pk, last_read_id__lt=message_id,
    ).update(last_read_id=message_id)
    Notification.objects.filter(
        user=request.user, message__room=chat_room, message__lte=message_id, read_at__isnull=True,
    ).update(read_at=timezone.now())
    if advanced and chat_room.is_direct and not UserProfile.objects.filter(
        user=request.user, send_read_receipts=False,
    ).exists():
        notify_room(chat_room.pk, {
            'type': 'read_receipt', 'username': request.user.username, 'id': message_id,
        })
    return JsonResponse({'success': True})


@require_http_methods(['GET', 'HEAD'])
def room(request, room_name):
    """Public preview for visitors; authenticated room content for participants."""
    if not request.user.is_authenticated:
        public_room = ChatRoom.objects.filter(name=room_name, is_private=False).first()
        if public_room is None:
            return redirect_to_login(request.get_full_path())
        related = with_activity(ChatRoom.objects.filter(
            is_private=False, category=public_room.category,
        ).exclude(pk=public_room.pk), request.user).order_by('-message_count', '-pk')[:4]
        return render(request, 'chat/room_preview.html', {
            'chat_room': public_room, 'related': related,
            'online_count': len(_presence_list(room_group_name(public_room.pk))),
        })
    chat_room = ChatRoom.objects.visible_to(request.user).select_related(
        'owner', 'dm_user_low__profile', 'dm_user_high__profile').filter(name=room_name).first()
    if chat_room is None:
        # The same answer whether the room is private or missing.
        flash.error(request, 'Camera nu există sau ai nevoie de o invitație.')
        return redirect('chat:index')
    messages = list(room_messages_for(chat_room, request.user).order_by(
        '-id')[:HISTORY_PAGE_SIZE + 1])
    has_more = len(messages) > HISTORY_PAGE_SIZE
    messages = messages[:HISTORY_PAGE_SIZE][::-1]
    preference = RoomPreference.objects.filter(user=request.user, room=chat_room).first()
    can_moderate = chat_room.can_moderate(request.user)
    is_owner = chat_room.owner_id == request.user.pk
    other, other_read = None, 0
    if chat_room.is_direct:
        other = chat_room.other_participant(request.user)
        if not UserProfile.objects.filter(user=other, send_read_receipts=False).exists():
            other_read = RoomPreference.objects.filter(user=other, room=chat_room).values_list(
                'last_read_id', flat=True).first() or 0
    title = chat_room.display_name_for(request.user)
    polls = chat_room.polls.filter(is_closed=False).select_related('creator').prefetch_related(
        'options__votes__user')[:10]
    return render(request, 'chat/room.html', {
        'chat_room': chat_room,
        'room_title': other.username if other else title,
        'other': other,
        'preference': preference,
        'is_owner': is_owner and not chat_room.is_direct,
        'can_moderate': can_moderate,
        'can_leave': chat_room.is_private and not chat_room.is_direct and not is_owner,
        'report_categories': MessageReport.Category.choices,
        'categories': RoomCategory.choices,
        'durations': DURATIONS.items(),
        'slow_modes': SLOW_MODE_CHOICES,
        'chat_messages': messages,
        'room_polls': [poll.serialize() for poll in polls],
        'config': {
            'room': chat_room.name,
            'title': title,
            'me': {'name': request.user.username, **person(request.user)},
            'direct': chat_room.is_direct,
            'private': chat_room.is_private,
            'canModerate': can_moderate,
            'canPin': can_moderate or chat_room.is_direct,
            'isOwner': is_owner,
            'topic': chat_room.topic,
            'description': chat_room.description,
            'reactions': ALLOWED_REACTIONS,
            'messages': [serialize_message(message) for message in messages],
            'hasMore': has_more,
            'pinned': [
                {'id': message.pk, 'username': message.user.username,
                 'message': message.summary(180)}
                for message in chat_room.messages.filter(
                    is_pinned=True).select_related('user').order_by('-id')[:15]
            ],
            'lastRead': preference.last_read_id if preference else -1,
            'otherRead': other_read,
            'blocked': list(UserBlock.objects.filter(blocker=request.user).values_list(
                'blocked__username', flat=True)),
        },
    })


@login_required
def room_messages(request, room_name):
    """JSON message history.

    ?before=<id>: page of messages older than <id> (infinite scroll upwards).
    ?after=<id>:  messages newer than <id>, oldest-first (reconnect catch-up;
                  repeat with the newest received id while has_more is true).
    ?around=<id>: a page centred on <id>, for links to an older message.
    """
    if _bump_rate(f'room-history:{request.user.pk}', 60) > 240:
        return JsonResponse({'error': 'Prea multe solicitări.'}, status=429)
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if not chat_room.can_access(request.user):
        return JsonResponse({'error': 'forbidden'}, status=403)
    messages = room_messages_for(chat_room, request.user)

    cursors = {}
    for name in ('after', 'before', 'around'):
        if name in request.GET:
            raw = request.GET[name]
            cursors[name] = 0 if name == 'after' and raw == '0' else parse_id(raw)
            if cursors[name] is None:
                return JsonResponse({'error': 'invalid cursor'}, status=400)

    def older(before, size):
        page = messages if before is None else messages.filter(id__lt=before)
        page = list(page.order_by('-id')[:size + 1])
        return page[:size][::-1], len(page) > size

    def newer(after, size):
        page = list(messages.filter(id__gt=after).order_by('id')[:size + 1])
        return page[:size], len(page) > size

    if 'after' in cursors:
        page, has_more = newer(cursors['after'], HISTORY_PAGE_SIZE)
    elif 'around' in cursors:
        half = HISTORY_PAGE_SIZE // 2
        before, has_more = older(cursors['around'] + 1, half)
        after, has_newer = newer(cursors['around'], half)
        return JsonResponse({
            'messages': [serialize_message(message) for message in before + after],
            'has_more': has_more, 'has_newer': has_newer,
        })
    else:
        page, has_more = older(cursors.get('before'), HISTORY_PAGE_SIZE)
    return JsonResponse({
        'messages': [serialize_message(message) for message in page], 'has_more': has_more,
    })


@login_required
def room_search(request, room_name):
    """Search message history inside a room by content or author username."""
    if _bump_rate(f'room-search:{request.user.pk}', 60) > 60:
        return JsonResponse({'error': 'Prea multe căutări.'}, status=429)
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if not chat_room.can_access(request.user):
        return JsonResponse({'error': 'forbidden'}, status=403)
    query = (request.GET.get('q') or '').strip()
    if len(query) < 2 or len(query) > 100:
        return JsonResponse({'messages': []})
    matches = room_messages_for(chat_room, request.user).filter(
        Q(content__icontains=query) | Q(user__username__icontains=query),
    ).order_by('-id')[:HISTORY_PAGE_SIZE]
    return JsonResponse({'messages': [serialize_message(message) for message in matches]})


@login_required
@require_http_methods(['POST'])
def save_message(request, room_name, message_id):
    chat_room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    message_id = parse_id(message_id)
    message = get_object_or_404(chat_room.messages, pk=message_id)
    saved = request.POST.get('saved')
    if saved not in ('true', 'false'):
        return JsonResponse({'error': 'invalid saved state'}, status=400)
    if _bump_rate(f'message-save:{request.user.pk}', 60) > 60:
        return JsonResponse({'error': 'Prea multe modificări.'}, status=429)
    if saved == 'true':
        SavedMessage.objects.get_or_create(user=request.user, message=message)
    else:
        SavedMessage.objects.filter(user=request.user, message=message).delete()
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({'is_saved': saved == 'true'})
    return redirect('chat:saved_messages')


@login_required
def saved_messages(request):
    visible_rooms = ChatRoom.objects.visible_to(request.user)
    bookmarks = SavedMessage.objects.filter(
        user=request.user, message__room__in=visible_rooms,
    ).select_related('message__user', 'message__room', 'message__room__dm_user_low',
                     'message__room__dm_user_high')
    page = Paginator(bookmarks, 24).get_page(request.GET.get('page'))
    for bookmark in page.object_list:
        bookmark.text = bookmark.message.summary(2000)
        bookmark.room_title = bookmark.message.room.display_name_for(request.user)
    return render(request, 'registration/saved_messages.html', {'page': page})


@login_required
@require_http_methods(['POST'])
def report_message(request, room_name, message_id):
    chat_room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    message = get_object_or_404(chat_room.messages, pk=parse_id(message_id))
    if message.user_id == request.user.pk:
        return JsonResponse({'error': 'Nu poți raporta propriul mesaj.'}, status=400)
    category = request.POST.get('category')
    details = request.POST.get('details', '').strip()
    if (category not in MessageReport.Category.values
            or len(details) > 300 or not valid_text(details)):
        return JsonResponse({'error': 'Alege un motiv valid.'}, status=400)
    if _bump_rate(f'message-report:{request.user.pk}', 3600) > 10:
        return JsonResponse({'error': 'Prea multe raportări. Încearcă mai târziu.'}, status=429)
    _, created = MessageReport.objects.get_or_create(
        reporter=request.user, message=message,
        defaults={
            'room': chat_room, 'category': category, 'details': details,
            'reported_user': message.user, 'reported_username': message.user.username,
            'room_name': chat_room.name, 'message_text': message.content,
            'attachment_key': Attachment.objects.filter(message=message).values_list(
                'key', flat=True).first() or '',
        },
    )
    return JsonResponse({'success': True, 'created': created})


@login_required
@require_http_methods(['POST'])
def create_room(request):
    """Creează o cameră nouă de chat (doar POST, JSON)."""
    room_name = request.POST.get('room_name', '').strip()
    description = request.POST.get('description', '').strip()

    category = request.POST.get('category', RoomCategory.GENERAL)

    if not room_name:
        return JsonResponse({'success': False, 'error': 'Numele camerei este obligatoriu'})
    if category not in RoomCategory.values or not valid_text(description):
        return JsonResponse({'success': False, 'error': 'Date invalide.'})
    if len(room_name) > 100:
        return JsonResponse({'success': False, 'error': 'Numele camerei este prea lung'})
    if room_name.lower().startswith('dm_'):
        return JsonResponse({
            'success': False, 'error': 'Acest prefix este rezervat mesajelor directe.',
        })
    # Room names must match the WebSocket route (\w+) with strict ASCII letters,
    # digits, and underscore (at least one alphanumeric character).
    if not ROOM_NAME_RE.fullmatch(room_name) or not room_name.strip('_'):
        return JsonResponse({
            'success': False,
            'error': 'Folosește doar litere, cifre și underscore în numele camerei.',
        })

    rate_key = f'room-create-rl:{request.user.pk}'
    if (cache.get(rate_key, 0) >= settings.ROOM_CREATION_RATE_LIMIT
            or _bump_rate(f'room-create-attempts:{request.user.pk}', 3600)
            > settings.ROOM_CREATION_RATE_LIMIT * 3):
        return JsonResponse({
            'success': False,
            'error': 'Ai creat prea multe camere recent. Încearcă mai târziu.',
        })

    is_private = request.POST.get('is_private') in ('on', 'true', '1')
    new_room, created = ChatRoom.objects.get_or_create(
        name=room_name,
        defaults={
            'description': description[:1000],
            'category': category,
            'owner': request.user,
            'is_private': is_private,
        },
    )
    if created:
        if is_private:
            new_room.members.add(request.user)
        _bump_rate(rate_key, 3600)
        return JsonResponse({'success': True, 'room_name': room_name})
    return JsonResponse({'success': False, 'error': 'Camera există deja'})


@login_required
@require_http_methods(['POST'])
def room_invite(request, room_name):
    """Owner-only: mint a signed invite link for a private room."""
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if chat_room.is_direct:
        return JsonResponse({
            'success': False, 'error': 'Mesajele directe rămân între două persoane.',
        }, status=403)
    if chat_room.owner_id != request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Doar proprietarul poate invita.'}, status=403)
    rate_key = f'room-invite-rl:{request.user.pk}'
    if _bump_rate(rate_key, 3600) > settings.ROOM_INVITE_RATE_LIMIT:
        return JsonResponse(
            {'success': False, 'error': 'Ai generat prea multe invitații recent.'},
            status=429,
        )
    token = signing.dumps(
        {'room_id': chat_room.pk, 'v': chat_room.invite_version},
        salt=INVITE_SALT,
    )
    link = public_url(request, reverse('chat:room_join', args=[token]))
    return JsonResponse({
        'success': True, 'invite_url': link,
        'qr': segno.make(link).svg_data_uri(scale=4, border=2, light='#fff'),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def room_join(request, token):
    """Redeem an invite link: become a member of the private room."""
    try:
        payload = signing.loads(token, salt=INVITE_SALT, max_age=INVITE_MAX_AGE)
    except signing.BadSignature:
        flash.error(request, 'Linkul de invitație este invalid sau a expirat.')
        return redirect('chat:index')
    if (
        not isinstance(payload, dict)
        or type(payload.get('room_id')) is not int
        or type(payload.get('v')) is not int
    ):
        flash.error(request, 'Invitația este veche sau invalidă. Cere un link nou.')
        return redirect('chat:index')
    chat_room = get_object_or_404(ChatRoom, pk=payload['room_id'])
    if payload['v'] != chat_room.invite_version:
        flash.error(request, 'Linkul de invitație a fost revocat de proprietar.')
        return redirect('chat:index')
    if chat_room.is_direct:
        return HttpResponseForbidden('Conversațiile directe nu acceptă invitații.')
    if chat_room.can_access(request.user):
        return redirect('chat:room', room_name=chat_room.name)
    if chat_room.sanctions.active().filter(
        user=request.user, kind=RoomSanction.Kind.BAN,
    ).exists():
        flash.error(request, 'Un moderator ți-a blocat accesul în această cameră.')
        return redirect('chat:index')
    if request.method == 'GET':
        return render(request, 'chat/invite.html', {'chat_room': chat_room})
    # Claim the current version under a write transaction. A concurrent kick,
    # revocation or deletion cannot race the membership grant.
    with transaction.atomic():
        valid = ChatRoom.objects.filter(
            pk=chat_room.pk, invite_version=payload['v'], is_private=True,
            dm_user_low__isnull=True,
        ).update(invite_version=F('invite_version'))
        if not valid:
            flash.error(request, 'Invitația a expirat sau a fost revocată.')
            return redirect('chat:index')
        chat_room.members.add(request.user)
    flash.success(request, f'Ai fost adăugat în camera {chat_room.name}.')
    return redirect('chat:room', room_name=chat_room.name)


@login_required
@require_http_methods(['POST'])
def room_revoke_invites(request, room_name):
    """Owner-only: rotate invite_version so all existing invite tokens stop working."""
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if chat_room.owner_id != request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Doar proprietarul poate revoca invitațiile.'},
            status=403,
        )
    ChatRoom.objects.filter(pk=chat_room.pk).update(invite_version=F('invite_version') + 1)
    chat_room.refresh_from_db(fields=['invite_version'])
    return JsonResponse({'success': True, 'invite_version': chat_room.invite_version})


@login_required
@require_http_methods(['POST'])
def room_kick_member(request, room_name):
    """Owner-only: remove a member from a private room and evict their live socket."""
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if chat_room.is_direct:
        return JsonResponse({
            'success': False, 'error': 'Participanții unui mesaj direct nu pot fi modificați.',
        }, status=403)
    if chat_room.owner_id != request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Doar proprietarul poate elimina membri.'},
            status=403,
        )
    username = (request.POST.get('username') or '').strip()
    if not username or username == request.user.username:
        return JsonResponse(
            {'success': False, 'error': 'Utilizator invalid pentru eliminare.'},
            status=400,
        )
    target = chat_room.members.filter(username=username).first()
    if target is None:
        return JsonResponse(
            {'success': False, 'error': 'Utilizatorul nu este membru al camerei.'},
            status=404,
        )
    with transaction.atomic():
        ChatRoom.objects.filter(pk=chat_room.pk).update(
            invite_version=F('invite_version') + 1,
        )
        chat_room.members.remove(target)
        log_moderation(chat_room, request.user, f'a eliminat din cameră: {target.username}')
    notify_room(chat_room.pk, {'type': 'member_kicked', 'username': target.username})
    return JsonResponse({'success': True, 'username': target.username})


@login_required
@require_http_methods(['POST'])
def room_leave(request, room_name):
    chat_room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    if not chat_room.is_private or chat_room.is_direct or chat_room.owner_id == request.user.pk:
        return HttpResponseForbidden('Nu poți părăsi această cameră.')
    chat_room.members.remove(request.user)
    notify_room(chat_room.pk, {
        'type': 'member_kicked', 'username': request.user.username,
        'error': 'Ai părăsit camera.',
    })
    flash.success(request, 'Ai părăsit camera.')
    return redirect('chat:index')


@login_required
@require_http_methods(['POST'])
def room_update(request, room_name):
    """Owner-only: update room description or privacy status."""
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if chat_room.owner_id != request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Doar proprietarul poate modifica setările camerei.'},
            status=403,
        )
    if (
        chat_room.is_direct and 'is_private' in request.POST
        and request.POST.get('is_private') not in ('on', 'true', '1')
    ):
        return JsonResponse({
            'success': False, 'error': 'Mesajele directe rămân private.',
        }, status=403)
    changes = {}
    if not all(valid_text(request.POST.get(key, '')) for key in ('description', 'topic')):
        return JsonResponse({'success': False, 'error': 'Text invalid.'}, status=400)
    if 'description' in request.POST:
        changes['description'] = request.POST.get('description', '').strip()[:1000]
    if 'topic' in request.POST:
        changes['topic'] = request.POST.get('topic', '').strip()[:250]
    if 'category' in request.POST and not chat_room.is_direct:
        if request.POST['category'] not in RoomCategory.values:
            return JsonResponse({'success': False, 'error': 'Categorie invalidă.'}, status=400)
        changes['category'] = request.POST['category']
    if 'slow_mode' in request.POST and not chat_room.is_direct:
        slow_mode = request.POST['slow_mode']
        if slow_mode not in map(str, SLOW_MODE_CHOICES):
            return JsonResponse({'success': False, 'error': 'Interval invalid.'}, status=400)
        changes['slow_mode'] = int(slow_mode)
    if 'is_private' in request.POST:
        private = request.POST.get('is_private') in ('on', 'true', '1')
        changes['is_private'] = private
        # Any visibility change invalidates invites from the previous audience.
        with transaction.atomic():
            ChatRoom.objects.filter(pk=chat_room.pk).exclude(is_private=private).update(
                invite_version=F('invite_version') + 1,
            )
            ChatRoom.objects.filter(pk=chat_room.pk).update(**changes)
            if private:
                chat_room.members.add(request.user)
    elif changes:
        ChatRoom.objects.filter(pk=chat_room.pk).update(**changes)
    chat_room.refresh_from_db()
    notify_room(
        chat_room.pk, {
            'type': 'room_access_changed',
            'is_private': chat_room.is_private,
            'description': chat_room.description,
            'topic': chat_room.topic,
        },
    )
    return JsonResponse({
        'success': True,
        'description': chat_room.description,
        'topic': chat_room.topic,
        'is_private': chat_room.is_private,
    })


@login_required
def room_export(request, room_name):
    """Export room conversation history as JSON or plain-text transcript."""
    if _bump_rate(f'room-export:{request.user.pk}', 60) > 6:
        return JsonResponse({'error': 'Prea multe exporturi.'}, status=429)
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if not chat_room.can_access(request.user):
        return HttpResponseForbidden('Acces interzis.')
    msgs = list(room_messages_for(chat_room).order_by('-id')[:501])
    truncated = len(msgs) > 500
    msgs = msgs[:500]
    msgs.reverse()
    fmt = (request.GET.get('format') or 'json').lower()
    if fmt == 'txt':
        now_str = timezone.localtime().strftime('%Y-%m-%d %H:%M')
        lines = [
            f'# Transcript #{chat_room.name} — exportat la {now_str}',
            ('Ultimele 500 de mesaje (există mesaje mai vechi).'
             if truncated else 'Istoric disponibil.'),
            '',
        ]
        for m in msgs:
            ts = timezone.localtime(m.timestamp).strftime('%Y-%m-%d %H:%M')
            lines.append(f'[{ts}] {m.user.username}: {m.content or m.summary(40)}')
        resp = HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8')
        resp['Content-Disposition'] = content_disposition_header(
            True, f'{chat_room.name}-transcript.txt',
        )
        return resp

    payload = {
        'room': chat_room.name,
        'description': chat_room.description,
        'topic': chat_room.topic,
        'exported_at': timezone.localtime().isoformat(),
        'messages_truncated': truncated,
        'messages': [serialize_message(m) for m in msgs],
    }
    resp = HttpResponse(
        json.dumps(payload, ensure_ascii=False, indent=2),
        content_type='application/json; charset=utf-8',
    )
    resp['Content-Disposition'] = content_disposition_header(True, f'{chat_room.name}-export.json')
    return resp


@login_required
@require_http_methods(['POST'])
def start_dm(request, username):
    """Find or create a 1-on-1 private direct-message room with another user."""
    User = get_user_model()
    target = User.objects.filter(username=username, is_active=True).first()
    if target is None:
        return JsonResponse(
            {'success': False, 'error': 'Conversația nu este disponibilă.'}, status=404,
        )
    if target.id == request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Nu poți deschide o conversație privată cu tine însuți.'},
            status=400,
        )
    low_id, high_id = sorted([request.user.id, target.id])
    pair = {'dm_user_low_id': low_id, 'dm_user_high_id': high_id}
    dm_room = ChatRoom.objects.filter(**pair).first()
    created = False
    if dm_room is None:
        blocked = UserBlock.objects.filter(
            Q(blocker=target, blocked=request.user) | Q(blocker=request.user, blocked=target),
        ).exists()
        # One answer for both cases: a block is not announced to the blocked person.
        if blocked or UserProfile.objects.filter(
            user=target, allow_new_direct_messages=False,
        ).exists():
            return JsonResponse(
                {'success': False, 'error': 'Acest utilizator nu acceptă conversații noi.'},
                status=403,
            )
        rate_key = f'room-create-rl:{request.user.pk}'
        if cache.get(rate_key, 0) >= settings.ROOM_CREATION_RATE_LIMIT:
            return JsonResponse({
                'success': False, 'error': 'Ai creat prea multe camere recent.',
            }, status=429)
        # The unique pair constraint also protects concurrent requests in both directions.
        with transaction.atomic():
            dm_room, created = ChatRoom.objects.get_or_create(
                **pair,
                defaults={
                    'name': f'dm_{secrets.token_hex(16)}',
                    'description': (
                        f'Mesaje directe între @{request.user.username} și @{target.username}'
                    ),
                    'owner': request.user,
                    'is_private': True,
                },
            )
            if created:
                dm_room.members.add(request.user, target)
        if created:
            _bump_rate(rate_key, 3600)
    room_url = reverse('chat:room', args=[dm_room.name])
    return JsonResponse({
        'success': True,
        'created': created,
        'room_name': dm_room.name,
        'url': room_url,
    })


@login_required
@require_http_methods(['POST'])
def start_dm_form(request):
    username = request.POST.get('username', '').strip()[:150]
    response = start_dm(request, username)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return response
    data = json.loads(response.content)
    if data.get('success'):
        return redirect('chat:room', room_name=data['room_name'])
    flash.error(request, data.get('error', 'Conversația nu este disponibilă.'))
    return redirect('chat:index')


@login_required
def user_profile_json(request, username):
    """Return public profile metadata and activity stats for a user."""
    if _bump_rate(f'profile-view:{request.user.pk}', 60) > 60:
        return JsonResponse({'error': 'Prea multe solicitări.'}, status=429)
    User = get_user_model()
    target = get_object_or_404(User, username=username, is_active=True)
    profile = UserProfile.objects.filter(user=target).first()
    return JsonResponse({
        'username': target.username,
        'joined': timezone.localtime(target.date_joined).strftime('%d.%m.%Y'),
        'bio': profile.bio if profile else '',
        'status_emoji': profile.status_emoji if profile else '',
        'status_text': profile.status_text if profile else '',
        'avatar_color': profile.avatar_color if profile else '',
        **person(target),
        'message_count': Message.objects.filter(user=target, room__is_private=False).count(),
        'is_blocked': UserBlock.objects.filter(blocker=request.user, blocked=target).exists(),
    })


@login_required
@require_http_methods(['POST'])
def room_delete(request, room_name):
    """Owner-only: delete the room (messages cascade) and evict live clients."""
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if chat_room.owner_id != request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Doar proprietarul poate șterge camera.'}, status=403)
    if chat_room.is_direct:
        # Whoever wrote first must not be able to erase the other person's messages.
        return JsonResponse(
            {'success': False, 'error': 'O conversație directă aparține ambelor persoane.'},
            status=403)
    room_id = chat_room.pk
    chat_room.delete()
    notify_room(room_id, {'type': 'room_deleted'})
    return JsonResponse({'success': True})


def healthz(request):
    """Liveness/readiness probe for uptime monitoring (no auth, no cache)."""
    try:
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT 1')
        cache.get('healthz-probe')
    except Exception:
        return JsonResponse({'status': 'error'}, status=503, headers={'Cache-Control': 'no-store'})
    return JsonResponse({'status': 'ok'}, headers={'Cache-Control': 'no-store'})


def public_url(request, path):
    return (settings.PUBLIC_ORIGIN + path if settings.PUBLIC_ORIGIN
            else request.build_absolute_uri(path))


# Shown on the page and published as structured data, so the two cannot diverge.
FAQ = (
    ('Cum intru într-o cameră de chat?',
     'Alege o cameră din lista publică și conectează-te. Vezi conversația de până acum și poți '
     'răspunde, reacționa sau trimite poze și mesaje vocale. Contul e gratuit, iar emailul e '
     'opțional.'),
    ('Cum fac o cameră doar pentru prietenii mei?',
     'Apasă Cameră nouă și activează „Doar cu invitație”. Din setările camerei creezi un link sau '
     'un cod QR valabil 7 zile. Poți anula oricând linkurile trimise și poți elimina membri.'),
    ('Cum pornesc un apel video de grup?',
     'În orice cameră apasă butonul Apel. Vezi întâi cum arăți, alegi camera și microfonul, apoi '
     'intri. Poți vorbi doar cu voce, partaja ecranul, ridica mâna sau trimite reacții.'),
    ('Trebuie să instalez ceva?',
     'Nu. micutu merge în browser, pe telefon și pe calculator. Dacă vrei, îl adaugi pe ecranul '
     'principal din meniul browserului și se deschide ca o aplicație.'),
    ('Ce fac dacă cineva mă deranjează?',
     'Din profilul persoanei o poți bloca, iar mesajele ei dispar pentru tine. Din meniul unui '
     'mesaj îl poți raporta. Proprietarul și moderatorii camerei pot opri mesajele cuiva sau îi '
     'pot bloca accesul.'),
    ('Mi-am uitat parola. Pot recupera contul?',
     'Da, cu unul dintre codurile de recuperare pe care le generezi din pagina Securitate. '
     'Generează-le cât ești conectat și păstrează-le într-un loc sigur.'),
)


def help_page(request):
    return render(request, 'chat/help.html', {'faq': FAQ})


def privacy_page(request):
    return render(request, 'chat/privacy.html')


def robots_txt(request):
    """Advertise public discovery without sending crawlers into application APIs."""
    sitemap_url = public_url(request, reverse('chat:sitemap_xml'))
    paths = [
        '/admin/', '/account/', '/create/', '/join/', '/dm/', '/users/', '/ice-servers/',
        '/room/*/messages/', '/room/*/search/', '/room/*/invite/', '/room/*/kick/',
        '/room/*/update/', '/room/*/delete/', '/room/*/export/', '/room/*/read/',
        '/room/*/favorite/', '/room/*/leave/', '/room/*/moderation/', '/quick/', '/activity/',
        '/files/', '/avatars/', '/reports/',
    ]
    lines = ['User-agent: *', 'Allow: /', *(f'Disallow: {path}' for path in paths),
             '', f'Sitemap: {sitemap_url}']
    return HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8')


def sitemap_xml(request):
    """Index only crawlable public content, splitting large directories into pages."""
    rooms = ChatRoom.objects.filter(is_private=False).order_by('pk').annotate(
        changed=Coalesce(Subquery(Message.objects.filter(
            room=OuterRef('pk')).order_by('-id').values('timestamp')[:1]), 'created_at'),
    ).values_list('name', 'changed')
    paginator = Paginator(rooms, 10000)
    sitemap_path = reverse('chat:sitemap_xml')
    raw_page = request.GET.get('page')
    if raw_page is None and paginator.num_pages > 1:
        parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        for number in paginator.page_range:
            location = xml_escape(public_url(request, f'{sitemap_path}?page={number}'))
            parts.append(f'<sitemap><loc>{location}</loc></sitemap>')
        parts.append('</sitemapindex>')
    else:
        page = paginator.get_page(raw_page or 1)
        if raw_page and str(page.number) != raw_page:
            raise Http404
        urls = []
        if page.number == 1:
            urls.extend((reverse(name), None) for name in (
                'chat:index', 'chat:help', 'chat:privacy'))
            # Empty categories have nothing to offer a visitor from a search engine.
            urls.extend(
                (reverse('chat:category', args=[category]), None)
                for category in ChatRoom.objects.filter(is_private=False).order_by(
                    'category').values_list('category', flat=True).distinct())
        urls.extend((reverse('chat:room', args=[name]), changed)
                    for name, changed in page.object_list)
        parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        parts.extend(
            f'<url><loc>{xml_escape(public_url(request, url))}</loc>'
            + (f'<lastmod>{changed.date().isoformat()}</lastmod>' if changed else '') + '</url>'
            for url, changed in urls
        )
        parts.append('</urlset>')
    return HttpResponse('\n'.join(parts) + '\n', content_type='application/xml; charset=utf-8')


def security_txt(request):
    """RFC 9116 security.txt discovery endpoint."""
    canonical = public_url(request, reverse('chat:security_txt'))
    lines = [
        'Contact: mailto:security@micutu.com',
        'Expires: 2027-06-30T23:59:59.000Z',
        'Preferred-Languages: ro, en',
        f'Canonical: {canonical}',
    ]
    return HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8')


def service_worker(request):
    """Serve sw.js from the root path so its scope covers the whole site."""
    path = finders.find('sw.js')
    if not path:
        raise Http404
    with open(path, 'rb') as f:
        response = HttpResponse(f.read(), content_type='application/javascript')
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response['Service-Worker-Allowed'] = '/'
    return response


@login_required
def ice_servers(request):
    """ICE servers for WebRTC. TURN credentials are short-lived HMAC tokens
    (coturn shared-secret mechanism) so we never ship a static password."""
    if settings.WEBRTC_FORCE_RELAY and not (settings.TURN_URLS and settings.TURN_SHARED_SECRET):
        return JsonResponse({'error': 'Relay indisponibil.'}, status=503)
    servers = []
    if settings.STUN_URLS:
        servers.append({'urls': settings.STUN_URLS})
    if settings.TURN_URLS and settings.TURN_SHARED_SECRET:
        if _bump_rate(f'turn-credentials:{request.user.pk}', 60) > 20:
            return JsonResponse({'error': 'Prea multe solicitări de apel.'}, status=429)
        expiry = int(time.time()) + settings.TURN_CREDENTIAL_TTL
        # coturn quotas use the stable REST identity; avoid exposing usernames in relay logs.
        username = f'{expiry}:video-{request.user.pk}'
        digest = hmac.new(
            settings.TURN_SHARED_SECRET.encode('utf-8'),
            username.encode('utf-8'),
            hashlib.sha1,
        ).digest()
        servers.append({
            'urls': settings.TURN_URLS,
            'username': username,
            'credential': base64.b64encode(digest).decode('ascii'),
        })
        if settings.WEBRTC_FORCE_RELAY:
            # Relay-only: peers never see each other's addresses.
            return JsonResponse({'iceServers': servers, 'iceTransportPolicy': 'relay'})
    return JsonResponse({'iceServers': servers})

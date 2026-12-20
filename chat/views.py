import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from xml.sax.saxutils import escape as xml_escape

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from redis.exceptions import RedisError
from django.conf import settings
from django.contrib import messages as flash
from django.contrib.auth import get_user_model, login, logout, views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.contrib.staticfiles import finders
from django.core import signing
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import connections
from django.db import transaction
from django.db.models import BigIntegerField, Count, Exists, F, Max, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods

from .consumers import _presence_list
from .forms import RegistrationForm
from .groups import room_group_name
from .models import (
    ALLOWED_REACTIONS, ChatRoom, Message, MessageReaction, MessageReport,
    RoomPreference, SavedMessage, UserProfile,
)
from .security import (
    bump_rate as _bump_rate, client_ip as _client_ip, login_rate_blocked, login_rate_keys,
    parse_id, valid_text,
)

logger = logging.getLogger(__name__)


def notify_room(room_id, event):
    """Publish committed room changes without undoing a successful database operation."""
    try:
        async_to_sync(get_channel_layer().group_send)(room_group_name(room_id), event)
    except (RedisError, TimeoutError):
        logger.warning('A room notification could not be delivered.')


# How many messages a history page returns.
HISTORY_PAGE_SIZE = 30

# Failed-login window (seconds) for the per-IP/per-username counters.
LOGIN_RATE_WINDOW = 600

# Signed invite links for private rooms.
INVITE_SALT = 'chat.room-invite'
INVITE_MAX_AGE = 7 * 24 * 3600  # seconds

# Strict ASCII room name pattern (prevents Unicode homograph spoofing).
ROOM_NAME_RE = re.compile(r'^[A-Za-z0-9_]+$')
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')


def _serialize_message(m):
    return {
        'id': m.id,
        'username': m.user.username,
        'message': m.content,
        'timestamp': timezone.localtime(m.timestamp).strftime('%H:%M'),
        'iso': timezone.localtime(m.timestamp).isoformat(),
        'edited': m.edited_at is not None,
        'edited_iso': timezone.localtime(m.edited_at).isoformat() if m.edited_at else None,
        'is_pinned': m.is_pinned,
        'reply_to': m.serialize_reply(),
        'reactions': m.serialize_reactions(),
        'is_saved': getattr(m, 'is_saved', False),
    }


def index(request):
    """Server-filtered room directory with per-account favorites and unread counts."""
    rooms = ChatRoom.objects.visible_to(request.user)
    query = request.GET.get('q', '').strip()[:100]
    kind = request.GET.get('kind', 'all')
    if query:
        rooms = rooms.filter(
            Q(name__icontains=query) | Q(description__icontains=query) | Q(topic__icontains=query)
            | Q(dm_user_low__username__icontains=query) | Q(dm_user_high__username__icontains=query)
        )
    filters = {'all': Q()}
    if request.user.is_authenticated:
        filters.update({
            'public': Q(is_private=False),
            'private': Q(is_private=True, dm_user_low__isnull=True),
        })
    order = ['-last_activity', '-created_at', '-pk']
    if request.user.is_authenticated:
        preferences = RoomPreference.objects.filter(user=request.user, room=OuterRef('pk'))
        rooms = rooms.annotate(
            is_favorite=Exists(preferences.filter(is_favorite=True)),
            has_preference=Exists(preferences),
            last_read_id=Coalesce(
                Subquery(preferences.values('last_read_id')[:1]), Value(0),
                output_field=BigIntegerField(),
            ),
        ).annotate(unread_count=Count('messages', filter=(
            Q(messages__id__gt=F('last_read_id')) & ~Q(messages__user=request.user)
            & (Q(has_preference=True) | Q(dm_user_low__isnull=False))
        ), distinct=True))
        filters.update({
            'mine': Q(owner=request.user), 'direct': Q(dm_user_low__isnull=False),
            'favorites': Q(is_favorite=True), 'unread': Q(unread_count__gt=0),
        })
        order.insert(0, '-is_favorite')
    if kind not in filters:
        kind = 'all'
    rooms = rooms.filter(filters[kind]).select_related('owner', 'dm_user_low', 'dm_user_high')
    rooms = rooms.annotate(
        message_count=Count('messages', distinct=True), last_activity=Max('messages__timestamp'),
    ).order_by(*order)
    page = Paginator(rooms, 24).get_page(request.GET.get('page'))
    for r in page.object_list:
        r.display_name = r.display_name_for(request.user)
        r.online_count = len(_presence_list(room_group_name(r.pk)))
    return render(request, 'chat/index.html', {
        'rooms': page.object_list, 'page': page, 'query': query, 'kind': kind,
        'registration_open': settings.ALLOW_REGISTRATION,
        'room_filters': [(key, label) for key, label in (
            ('all', 'Toate'), ('favorites', 'Favorite'), ('unread', 'Necitite'),
            ('public', 'Publice'), ('private', 'Private'), ('direct', 'Mesaje directe'),
            ('mine', 'Create de mine'),
        ) if key in filters],
    })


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
    RoomPreference.objects.filter(pk=preference.pk, last_read_id__lt=message_id).update(
        last_read_id=message_id,
    )
    return JsonResponse({'success': True})


@require_http_methods(['GET', 'HEAD'])
def room(request, room_name):
    """Public preview for visitors; authenticated room content for participants."""
    if not request.user.is_authenticated:
        public_room = ChatRoom.objects.filter(name=room_name, is_private=False).first()
        if public_room is None:
            return redirect_to_login(request.get_full_path())
        return render(request, 'chat/room_preview.html', {'chat_room': public_room})
    chat_room = get_object_or_404(
        ChatRoom.objects.select_related('dm_user_low', 'dm_user_high'), name=room_name,
    )
    if not chat_room.can_access(request.user):
        flash.error(request, 'Camera este privată. Ai nevoie de o invitație.')
        return redirect('chat:index')
    # Last page of messages, returned oldest-first for display.
    messages = list(
        chat_room.messages
        .annotate(is_saved=Exists(SavedMessage.objects.filter(
            user=request.user, message=OuterRef('pk'),
        )))
        .select_related('user', 'reply_to__user')
        .prefetch_related('reactions__user')
        .order_by('-id')[:HISTORY_PAGE_SIZE]
    )
    messages.reverse()
    for m in messages:
        m.reactions_data = m.serialize_reactions()
        m.reactions_json = json.dumps(m.reactions_data)

    pinned_messages = list(
        chat_room.messages.filter(is_pinned=True)
        .select_related('user')
        .order_by('-id')[:15]
    )
    room_members = []
    if chat_room.is_private and chat_room.owner_id == request.user.id:
        room_members = list(
            chat_room.members.exclude(pk=request.user.pk).order_by('username')
        )

    room_polls = [
        p.serialize()
        for p in chat_room.polls
        .select_related('creator')
        .prefetch_related('options__votes__user')[:5]
    ]

    preference = RoomPreference.objects.filter(user=request.user, room=chat_room).first()
    return render(request, 'chat/room.html', {
        'preference': preference,
        'report_categories': MessageReport.Category.choices,
        'can_moderate': not chat_room.is_direct and (
            chat_room.owner_id == request.user.pk or request.user.is_staff
        ),
        'room_name': room_name,
        'room_title': chat_room.display_name_for(request.user),
        'chat_room': chat_room,
        'chat_messages': messages,
        'pinned_messages': pinned_messages,
        'room_members': room_members,
        'allowed_reactions': ALLOWED_REACTIONS,
        'room_polls': room_polls,
    })


@login_required
def room_messages(request, room_name):
    """JSON message history.

    ?before=<id>: page of messages older than <id> (infinite scroll upwards).
    ?after=<id>:  messages newer than <id>, oldest-first (reconnect catch-up;
                  repeat with the newest received id while has_more is true).
    """
    if _bump_rate(f'room-history:{request.user.pk}', 60) > 240:
        return JsonResponse({'error': 'Prea multe solicitări.'}, status=429)
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if not chat_room.can_access(request.user):
        return JsonResponse({'error': 'forbidden'}, status=403)
    qs = (
        chat_room.messages
        .annotate(is_saved=Exists(SavedMessage.objects.filter(
            user=request.user, message=OuterRef('pk'),
        )))
        .select_related('user', 'reply_to__user')
        .prefetch_related('reactions__user')
    )

    raw_after = request.GET.get('after')
    after = 0 if raw_after == '0' else parse_id(raw_after)
    before = parse_id(request.GET.get('before'))
    if ('after' in request.GET and after is None) or ('before' in request.GET and before is None):
        return JsonResponse({'error': 'invalid cursor'}, status=400)
    if after is not None:
        page = list(qs.filter(id__gt=after).order_by('id')[:HISTORY_PAGE_SIZE + 1])
        has_more = len(page) > HISTORY_PAGE_SIZE
        page = page[:HISTORY_PAGE_SIZE]
    else:
        newest_first = qs.order_by('-id')
        if before is not None:
            newest_first = newest_first.filter(id__lt=before)
        page = list(newest_first[:HISTORY_PAGE_SIZE + 1])
        has_more = len(page) > HISTORY_PAGE_SIZE
        page = page[:HISTORY_PAGE_SIZE]
        page.reverse()

    data = [_serialize_message(m) for m in page]
    return JsonResponse({'messages': data, 'has_more': has_more})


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
    matches = list(
        chat_room.messages
        .annotate(is_saved=Exists(SavedMessage.objects.filter(
            user=request.user, message=OuterRef('pk'),
        )))
        .select_related('user', 'reply_to__user')
        .prefetch_related('reactions__user')
        .filter(Q(content__icontains=query) | Q(user__username__icontains=query))
        .order_by('-id')[:HISTORY_PAGE_SIZE]
    )
    return JsonResponse({'messages': [_serialize_message(m) for m in matches]})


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
        defaults={'room': chat_room, 'category': category, 'details': details},
    )
    return JsonResponse({'success': True, 'created': created})


@login_required
@require_http_methods(['POST'])
def create_room(request):
    """Creează o cameră nouă de chat (doar POST, JSON)."""
    room_name = request.POST.get('room_name', '').strip()
    description = request.POST.get('description', '').strip()

    if not room_name:
        return JsonResponse({'success': False, 'error': 'Numele camerei este obligatoriu'})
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
    if cache.get(rate_key, 0) >= settings.ROOM_CREATION_RATE_LIMIT:
        return JsonResponse({
            'success': False,
            'error': 'Ai creat prea multe camere recent. Încearcă mai târziu.',
        })

    is_private = request.POST.get('is_private') in ('on', 'true', '1')
    new_room, created = ChatRoom.objects.get_or_create(
        name=room_name,
        defaults={
            'description': description[:1000],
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
    if cache.get(rate_key, 0) >= getattr(settings, 'ROOM_INVITE_RATE_LIMIT', 30):
        return JsonResponse(
            {'success': False, 'error': 'Ai generat prea multe invitații recent.'},
            status=429,
        )
    _bump_rate(rate_key, 3600)
    token = signing.dumps(
        {'room_id': chat_room.pk, 'v': chat_room.invite_version},
        salt=INVITE_SALT,
    )
    link = public_url(request, reverse('chat:room_join', args=[token]))
    return JsonResponse({'success': True, 'invite_url': link})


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
    if 'description' in request.POST:
        changes['description'] = request.POST.get('description', '').strip()[:1000]
    if 'topic' in request.POST:
        changes['topic'] = request.POST.get('topic', '').strip()[:250]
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
    msgs = list(
        chat_room.messages
        .select_related('user', 'reply_to__user')
        .prefetch_related('reactions__user')
        .order_by('-id')[:501]
    )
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
            lines.append(f'[{ts}] {m.user.username}: {m.content}')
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
        'messages': [_serialize_message(m) for m in msgs],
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
        if UserProfile.objects.filter(user=target, allow_new_direct_messages=False).exists():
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
        'message_count': Message.objects.filter(user=target, room__is_private=False).count(),
    })


@login_required
def profile_view(request):
    """Self-service user profile page with custom status, bio, avatar color, and stats."""
    if request.method == 'POST':
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        profile.bio = (request.POST.get('bio') or '').strip()[:300]
        profile.status_emoji = (request.POST.get('status_emoji') or '').strip()[:16]
        profile.status_text = (request.POST.get('status_text') or '').strip()[:80]
        raw_color = (request.POST.get('avatar_color') or '').strip()
        profile.avatar_color = raw_color if HEX_COLOR_RE.fullmatch(raw_color) else ''
        if 'dm_preference' in request.POST:
            profile.allow_new_direct_messages = (
                request.POST.get('allow_new_direct_messages') == 'on'
            )
        profile.save()
        flash.success(request, 'Profilul tău a fost actualizat.')
        return redirect('chat:profile')

    profile = UserProfile.objects.filter(user=request.user).first()
    if profile is None:
        profile = UserProfile(user=request.user)
    stats = {
        'messages_sent': Message.objects.filter(user=request.user).count(),
        'rooms_owned': ChatRoom.objects.filter(owner=request.user).count(),
        'rooms_joined': request.user.joined_rooms.count(),
        'reactions_received': MessageReaction.objects.filter(message__user=request.user).count(),
    }
    return render(request, 'registration/profile.html', {
        'profile': profile,
        'stats': stats,
    })


@login_required
def account_export(request):
    """Self-service GDPR/privacy export of the user's own account data and messages."""
    if _bump_rate(f'account-export:{request.user.pk}', 60) > 3:
        return JsonResponse({'error': 'Prea multe exporturi.'}, status=429)
    profile = UserProfile.objects.filter(user=request.user).first()
    own_messages = list(
        Message.objects.filter(user=request.user)
        .select_related('room')
        .order_by('-id')[:1001]
    )
    payload = {
        'username': request.user.username,
        'email': request.user.email,
        'date_joined': timezone.localtime(request.user.date_joined).isoformat(),
        'profile': {
            'bio': profile.bio if profile else '',
            'status_emoji': profile.status_emoji if profile else '',
            'status_text': profile.status_text if profile else '',
            'avatar_color': profile.avatar_color if profile else '',
            'allow_new_direct_messages': profile.allow_new_direct_messages if profile else True,
        },
        'owned_rooms': list(
            ChatRoom.objects.filter(owner=request.user).values_list('name', flat=True)
        ),
        'room_preferences': list(RoomPreference.objects.filter(user=request.user).values(
            'room__name', 'is_favorite', 'last_read_id',
        )),
        'saved_message_ids': list(SavedMessage.objects.filter(user=request.user).values_list(
            'message_id', flat=True,
        )),
        'reports': list(MessageReport.objects.filter(reporter=request.user).values(
            'message_id', 'category', 'details',
        )),
        'messages_truncated': len(own_messages) > 1000,
        'messages': [
            {
                'id': m.id,
                'room': m.room.name,
                'content': m.content,
                'timestamp': timezone.localtime(m.timestamp).isoformat(),
            }
            for m in own_messages[:1000]
        ],
    }
    resp = HttpResponse(
        json.dumps(payload, ensure_ascii=False, indent=2),
        content_type='application/json; charset=utf-8',
    )
    resp['Content-Disposition'] = content_disposition_header(
        True, f'{request.user.username}-data-export.json',
    )
    return resp


@login_required
@require_http_methods(['POST'])
def room_delete(request, room_name):
    """Owner-only: delete the room (messages cascade) and evict live clients."""
    chat_room = get_object_or_404(ChatRoom, name=room_name)
    if chat_room.owner_id != request.user.id:
        return JsonResponse(
            {'success': False, 'error': 'Doar proprietarul poate șterge camera.'}, status=403)
    room_id = chat_room.pk
    chat_room.delete()
    notify_room(room_id, {'type': 'room_deleted'})
    return JsonResponse({'success': True})


def register(request):
    """Public self-registration with per-IP rate limiting."""
    if not settings.ALLOW_REGISTRATION:
        return HttpResponseForbidden('Înregistrarea este dezactivată.')
    if request.user.is_authenticated:
        return redirect('chat:index')

    next_url = request.POST.get('next', request.GET.get('next', ''))
    if not url_has_allowed_host_and_scheme(
        next_url, {request.get_host()}, require_https=request.is_secure(),
    ):
        next_url = ''
    rate_error = None
    if request.method == 'POST':
        ip = _client_ip(request)
        cache_key = f'registration-rl:{ip}'
        attempts = _bump_rate(f'registration-attempts:{ip}', 3600)
        if (cache.get(cache_key, 0) >= settings.REGISTRATION_RATE_LIMIT
                or attempts > max(settings.REGISTRATION_RATE_LIMIT * 4, 20)):
            rate_error = 'Prea multe înregistrări de la această adresă. Încearcă mai târziu.'
            form = RegistrationForm()
        else:
            form = RegistrationForm(request.POST)
            if form.is_valid():
                user = form.save()
                # Count only successful registrations against the limit.
                _bump_rate(cache_key, 3600)
                login(request, user)
                return redirect(next_url or 'chat:index')
    else:
        form = RegistrationForm()

    return render(request, 'registration/register.html', {
        'form': form,
        'rate_error': rate_error,
        'next': next_url,
    })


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


def help_page(request):
    return render(request, 'chat/help.html')


def privacy_page(request):
    return render(request, 'chat/privacy.html')


def robots_txt(request):
    """Advertise public discovery without sending crawlers into application APIs."""
    sitemap_url = public_url(request, reverse('chat:sitemap_xml'))
    paths = [
        '/admin/', '/account/', '/create/', '/join/', '/dm/', '/users/', '/ice-servers/',
        '/room/*/messages/', '/room/*/search/', '/room/*/invite/', '/room/*/kick/',
        '/room/*/update/', '/room/*/delete/', '/room/*/export/', '/room/*/read/',
        '/room/*/favorite/', '/room/*/leave/',
    ]
    lines = ['User-agent: *', 'Allow: /', *(f'Disallow: {path}' for path in paths),
             '', f'Sitemap: {sitemap_url}']
    return HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8')


def sitemap_xml(request):
    """Index only crawlable public content, splitting large directories into pages."""
    rooms = ChatRoom.objects.filter(is_private=False).order_by('pk').values_list('name', flat=True)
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
            urls.extend(reverse(name) for name in ('chat:index', 'chat:help', 'chat:privacy'))
        urls.extend(reverse('chat:room', args=[name]) for name in page.object_list)
        parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        parts.extend(
            f'<url><loc>{xml_escape(public_url(request, url))}</loc></url>' for url in urls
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


class CustomLoginView(auth_views.LoginView):
    """Login with brute-force protection.

    Failed attempts are counted per client IP and per target username (so a
    distributed attack on one account is also slowed). Successful logins are
    never counted; a blocked attempt is not counted either.
    """

    template_name = 'registration/login.html'
    redirect_authenticated_user = True

    def post(self, request, *args, **kwargs):
        self._rate_keys = login_rate_keys(request)
        if login_rate_blocked(self._rate_keys):
            kwargs = self.get_form_kwargs()
            kwargs.pop('data', None)
            kwargs.pop('files', None)
            form = self.get_form_class()(**kwargs)
            return self.render_to_response(self.get_context_data(
                form=form, rate_error='Prea multe încercări eșuate. Așteaptă câteva minute.',
            ))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        for key in getattr(self, '_rate_keys', []):
            _bump_rate(key, LOGIN_RATE_WINDOW)
        return super().form_invalid(form)

    def get_success_url(self):
        return self.get_redirect_url() or reverse_lazy('chat:index')


class CustomLogoutView(auth_views.LogoutView):
    next_page = reverse_lazy('chat:index')


class CustomPasswordChangeView(auth_views.PasswordChangeView):
    template_name = 'registration/password_change.html'
    success_url = reverse_lazy('chat:index')

    def post(self, request, *args, **kwargs):
        self._rate_keys = [
            f'pwchange-rl:user:{request.user.pk}',
            f'pwchange-rl:ip:{_client_ip(request)}',
        ]
        if any(cache.get(k, 0) >= settings.LOGIN_RATE_LIMIT for k in self._rate_keys):
            kwargs = self.get_form_kwargs()
            kwargs.pop('data', None)
            kwargs.pop('files', None)
            form = self.get_form_class()(**kwargs)
            return self.render_to_response(self.get_context_data(
                form=form, rate_error='Prea multe încercări eșuate. Așteaptă câteva minute.',
            ))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        for key in getattr(self, '_rate_keys', []):
            _bump_rate(key, LOGIN_RATE_WINDOW)
        return super().form_invalid(form)

    def form_valid(self, form):
        flash.success(self.request, 'Parola a fost schimbată.')
        return super().form_valid(form)


@login_required
def delete_account(request):
    """Self-service account deletion; requires the current password.

    Hard delete: the user's messages and private owned rooms cascade with the
    account, so the data actually leaves the database and private rooms never
    become orphaned without an owner.
    """
    error = None
    if request.method == 'POST':
        rate_keys = [
            f'delacc-rl:user:{request.user.pk}',
            f'delacc-rl:ip:{_client_ip(request)}',
        ]
        if any(cache.get(k, 0) >= settings.LOGIN_RATE_LIMIT for k in rate_keys):
            error = 'Prea multe încercări eșuate. Așteaptă câteva minute.'
        elif request.user.check_password(request.POST.get('password', '')):
            user = request.user
            with transaction.atomic():
                private_rooms = list(
                    ChatRoom.objects.filter(
                        Q(owner=user, is_private=True) | Q(dm_user_low=user) | Q(dm_user_high=user)
                    ).values_list('pk', flat=True)
                )
                ChatRoom.objects.filter(owner=user, is_private=True).delete()
                user.delete()
            logout(request)
            for room_id in private_rooms:
                notify_room(room_id, {'type': 'room_deleted'})
            flash.success(request, 'Contul și mesajele tale au fost șterse definitiv.')
            return redirect('chat:index')
        else:
            for k in rate_keys:
                _bump_rate(k, LOGIN_RATE_WINDOW)
            error = 'Parolă incorectă.'
    return render(request, 'registration/delete_account.html', {'error': error})

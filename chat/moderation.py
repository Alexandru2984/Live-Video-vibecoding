"""Room moderation: roles, temporary sanctions, slow mode and personal blocks."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from .groups import notify_room, notify_user
from .models import ChatRoom, ModerationEntry, PostRefused, RoomSanction, UserBlock
from .security import bump_rate

# Offered durations in seconds; 0 has no end.
DURATIONS = {'600': '10 minute', '3600': 'o oră', '86400': 'o zi', '604800': '7 zile',
             '0': 'nelimitat'}
SLOW_MODE_CHOICES = (0, 5, 10, 30, 60, 300)
MAX_BLOCKS = 500


def log_moderation(room, actor, summary):
    ModerationEntry.objects.create(room=room, actor=actor, summary=summary[:300])


def check_slow_mode(room, user):
    if not room.slow_mode or room.can_moderate(user):
        return
    # cache.add is atomic, so parallel tabs cannot share one waiting period.
    if not cache.add(f'slow:{room.pk}:{user.pk}', 1, room.slow_mode):
        raise PostRefused(f'Mod lent: poți trimite un mesaj la {room.slow_mode} secunde.')


def _refuse(message, status=403):
    return JsonResponse({'success': False, 'error': message}, status=status)


def _moderated_room(request, room_name):
    """Resolve the room through visibility, so its existence is not disclosed."""
    room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    return room if room.can_moderate(request.user) else None


@login_required
@require_safe
def room_moderation(request, room_name):
    room = _moderated_room(request, room_name)
    if room is None:
        return _refuse('Doar moderatorii pot vedea această listă.')
    return JsonResponse({
        'is_owner': room.owner_id == request.user.pk or request.user.is_staff,
        'owner': room.owner.username if room.owner else None,
        'moderators': list(room.moderators.order_by('username').values_list('username', flat=True)),
        'members': list(room.members.order_by('username').values_list('username', flat=True)[:200])
        if room.is_private else [],
        'sanctions': [
            {'username': item.user.username, 'kind': item.kind,
             'until': timezone.localtime(item.until).isoformat() if item.until else None}
            for item in room.sanctions.active().select_related('user').order_by('-pk')[:100]
        ],
        'log': [
            {'actor': entry.actor.username if entry.actor else 'cont șters',
             'summary': entry.summary, 'at': timezone.localtime(entry.created_at).isoformat()}
            for entry in room.moderation_log.select_related('actor')[:30]
        ],
    })


@login_required
@require_http_methods(['POST'])
def room_moderate(request, room_name):
    room = _moderated_room(request, room_name)
    if room is None:
        return _refuse('Doar moderatorii pot face asta.')
    if bump_rate(f'moderate:{request.user.pk}', 60) > 60:
        return _refuse('Prea multe acțiuni. Așteaptă un minut.', 429)
    action = request.POST.get('action')
    target = get_user_model().objects.filter(
        username=request.POST.get('username', '')[:150], is_active=True,
    ).first()
    if target is None:
        return _refuse('Utilizatorul nu există.', 404)
    # Staff act on any group room; a moderator cannot act on peers or on the owner.
    leads = room.owner_id == request.user.pk or request.user.is_staff
    protected = (
        target == request.user or target.pk == room.owner_id or target.is_staff
        or (not leads and room.moderators.filter(pk=target.pk).exists())
    )
    if action in ('promote', 'demote', 'transfer'):
        if not leads:
            return _refuse('Doar proprietarul poate schimba rolurile.')
        return _change_role(request, room, target, action)
    if action in ('mute', 'ban'):
        if protected:
            return _refuse('Nu poți sancționa acest utilizator.')
        duration = request.POST.get('duration', '3600')
        if duration not in DURATIONS:
            return _refuse('Durată invalidă.', 400)
        until = timezone.now() + timedelta(seconds=int(duration)) if int(duration) else None
        with transaction.atomic():
            RoomSanction.objects.update_or_create(
                room=room, user=target, kind=action,
                defaults={'until': until, 'created_by': request.user},
            )
            if action == 'ban':
                room.moderators.remove(target)
                if room.is_private:
                    # A temporary ban must not end with an old invitation still in hand.
                    room.members.remove(target)
                    ChatRoom.objects.filter(pk=room.pk).update(
                        invite_version=F('invite_version') + 1)
            verb = 'a blocat accesul lui' if action == 'ban' else 'i-a oprit mesajele lui'
            log_moderation(room, request.user,
                           f'{verb} {target.username} ({DURATIONS[duration]})')
        if action == 'ban':
            notify_room(room.pk, {
                'type': 'member_kicked', 'username': target.username,
                'error': 'Un moderator ți-a blocat accesul în această cameră.',
            })
        else:
            notify_room(room.pk, {'type': 'member_muted', 'username': target.username})
        return JsonResponse({'success': True})
    if action in ('unmute', 'unban'):
        kind = action.removeprefix('un')
        removed, _ = room.sanctions.filter(user=target, kind=kind).delete()
        if removed:
            verb = 'a redat accesul lui' if kind == 'ban' else 'a reactivat mesajele lui'
            log_moderation(room, request.user, f'{verb} {target.username}')
        return JsonResponse({'success': True})
    return _refuse('Acțiune necunoscută.', 400)


def _change_role(request, room, target, action):
    if target.pk == room.owner_id or not room.can_access(target):
        return _refuse('Persoana trebuie să aibă acces la cameră și să nu o dețină deja.', 400)
    with transaction.atomic():
        if action == 'promote':
            room.moderators.add(target)
            summary = f'a dat rolul de moderator: {target.username}'
        elif action == 'demote':
            room.moderators.remove(target)
            summary = f'a retras rolul de moderator: {target.username}'
        else:
            previous = room.owner
            ChatRoom.objects.filter(pk=room.pk).update(owner=target)
            room.moderators.remove(target)
            if previous is not None:
                room.moderators.add(previous)
                if room.is_private:
                    room.members.add(previous)
            summary = f'a transferat camera către {target.username}'
        log_moderation(room, request.user, summary)
    notify_room(room.pk, {'type': 'roles_changed'})
    return JsonResponse({'success': True})


@login_required
@require_http_methods(['POST'])
def user_block(request, username):
    target = get_object_or_404(get_user_model(), username=username, is_active=True)
    if target == request.user:
        return _refuse('Nu te poți bloca pe tine.', 400)
    if bump_rate(f'block:{request.user.pk}', 60) > 30:
        return _refuse('Prea multe modificări.', 429)
    blocked = request.POST.get('blocked') == 'true'
    if not blocked:
        UserBlock.objects.filter(blocker=request.user, blocked=target).delete()
    elif UserBlock.objects.filter(blocker=request.user).count() >= MAX_BLOCKS:
        return _refuse('Lista de persoane blocate este plină.', 400)
    else:
        UserBlock.objects.get_or_create(blocker=request.user, blocked=target)
    notify_user(request.user.pk, {
        'type': 'block_changed', 'username': target.username, 'blocked': blocked,
    })
    return JsonResponse({'success': True, 'blocked': blocked})

"""Images, voice messages and avatars.

Uploaded bytes are never served as received: images are decoded and re-encoded, which
drops location metadata and anything hidden in the file. Audio cannot be transcoded
here, so it is served with a fixed type inside a sandboxed response.
"""

import shutil
import threading
from io import BytesIO

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, permission_required
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Sum
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods, require_safe
from PIL import Image, ImageOps, UnidentifiedImageError

from .groups import notify_room
from .live import announce_message
from .models import Attachment, ChatRoom, Message, MessageReport, PostRefused, UserProfile, \
    new_file_key
from .moderation import check_slow_mode
from .security import bump_rate, parse_id, valid_text
from .serializers import room_messages, serialize_message

User = get_user_model()
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VOICE_BYTES = 3 * 1024 * 1024
MAX_VOICE_SECONDS = 180
IMAGE_SIDE = 1600
AVATAR_SIDE = 256
# Decoding must fit next to the rest of the service in 256 MB. Measured peaks at these sizes
# are about 80 MB; baseline JPEG can be decoded at a reduced size, the others cannot.
MAX_JPEG_PIXELS = 50_000_000
MAX_PIXELS = {'JPEG': 12_000_000, 'PNG': 6_000_000, 'GIF': 6_000_000, 'WEBP': 4_200_000}
ORIENTATION = 0x0112
# Uploads stop before they could fill the disk shared with the database.
MIN_FREE_BYTES = 2 * 1024 ** 3

# One image at a time, for the same memory limit.
_decoder = threading.BoundedSemaphore(1)


QUOTA_MESSAGE = 'Ai atins limita de spațiu. Șterge din fișierele vechi.'


class UploadError(Exception):
    pass


class QuotaExceeded(Exception):
    pass


def stored_bytes(user):
    return user.attachments.aggregate(total=Sum('size'))['total'] or 0


def encode_image(upload, side, square=False):
    """Decode, orient, shrink and re-encode; returns (bytes, width, height)."""
    if not _decoder.acquire(timeout=20):
        raise UploadError('Se procesează multe imagini. Reîncearcă imediat.')
    try:
        with Image.open(upload, formats=('JPEG', 'PNG', 'WEBP', 'GIF')) as image:
            baseline = image.format == 'JPEG' and not image.info.get('progressive')
            limit = MAX_JPEG_PIXELS if baseline else MAX_PIXELS[image.format]
            if image.width * image.height > limit:
                raise UploadError('Imaginea are dimensiuni prea mari.')
            image.draft('RGB', (side, side))  # only affects JPEG
            if image.mode not in ('RGB', 'RGBA'):
                orientation = image.getexif().get(ORIENTATION)
                image = image.convert('RGBA' if image.has_transparency_data else 'RGB')
                if orientation:
                    image.getexif()[ORIENTATION] = orientation
            # Shrinking in place first keeps every later copy small.
            image.thumbnail((side * 4, side * 4) if square else (side, side))
            image = ImageOps.exif_transpose(image)
        if square:
            image = ImageOps.fit(image, (side, side))
        image.info = {}
        output = BytesIO()
        image.save(output, 'WEBP', quality=82)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError,
            ValueError) as error:
        raise UploadError('Fișierul nu este o imagine validă.') from error
    finally:
        _decoder.release()
    return output.getvalue(), image.width, image.height


def voice_type(head):
    if head.startswith(b'\x1aE\xdf\xa3'):
        return 'audio/webm'
    if head.startswith(b'OggS'):
        return 'audio/ogg'
    if head[4:8] == b'ftyp':
        return 'audio/mp4'
    raise UploadError('Formatul înregistrării nu este acceptat.')


def read_attachment(upload, kind, duration):
    """Turn an upload into (bytes, Attachment fields)."""
    if kind == Message.Kind.VOICE:
        if upload.size > MAX_VOICE_BYTES:
            raise UploadError('Înregistrarea este prea mare.')
        data = upload.read()
        seconds = parse_id(duration)
        return data, {
            'content_type': voice_type(data[:12]),
            'duration': min(seconds or 1, MAX_VOICE_SECONDS),
        }
    if upload.size > MAX_IMAGE_BYTES:
        raise UploadError('Imaginea poate avea cel mult 8 MB.')
    data, width, height = encode_image(upload, IMAGE_SIDE)
    return data, {'content_type': 'image/webp', 'width': width, 'height': height}


@login_required
@require_http_methods(['POST'])
def room_upload(request, room_name):
    room = get_object_or_404(ChatRoom.objects.visible_to(request.user), name=room_name)
    upload = request.FILES.get('file')
    kind = request.POST.get('kind')
    caption = request.POST.get('caption', '').strip()
    if (upload is None or kind not in (Message.Kind.IMAGE, Message.Kind.VOICE)
            or len(caption) > 1000 or not valid_text(caption)):
        return JsonResponse({'error': 'Fișier invalid.'}, status=400)
    if bump_rate(f'upload:{request.user.pk}', 600) > 30:
        return JsonResponse({'error': 'Ai trimis prea multe fișiere. Revino în câteva minute.'},
                            status=429)
    if stored_bytes(request.user) >= settings.UPLOAD_QUOTA_BYTES:
        return JsonResponse({'error': QUOTA_MESSAGE}, status=413)  # before the costly decoding
    if shutil.disk_usage(settings.DATABASE_PATH.parent).free < MIN_FREE_BYTES:
        return JsonResponse({'error': 'Încărcările sunt oprite temporar.'}, status=503)
    try:
        room.check_can_post(request.user)
        data, fields = read_attachment(upload, kind, request.POST.get('duration'))
        check_slow_mode(room, request.user)
    except (PostRefused, UploadError) as error:
        return JsonResponse({'error': str(error)}, status=400)
    reply_to = parse_id(request.POST.get('reply_to'))
    parent = room.messages.filter(pk=reply_to).first() if reply_to else None
    attachment = Attachment(uploader=request.user, key=new_file_key(), size=len(data), **fields)
    default_storage.save(attachment.path, ContentFile(data))
    try:
        with transaction.atomic():
            # Uploads of one account wait for each other here: on PostgreSQL for this row, on
            # SQLite for the write lock that the transaction took when it began. The check above
            # only sees what was stored before this file was decoded.
            User.objects.select_for_update().get(pk=request.user.pk)
            if stored_bytes(request.user) + attachment.size > settings.UPLOAD_QUOTA_BYTES:
                raise QuotaExceeded
            attachment.message = Message.objects.create(
                room=room, user=request.user, kind=kind, content=caption, reply_to=parent,
            )
            attachment.save()
    except QuotaExceeded:
        default_storage.delete(attachment.path)
        return JsonResponse({'error': QUOTA_MESSAGE}, status=413)
    except BaseException:
        default_storage.delete(attachment.path)
        raise
    message = room_messages(room).get(pk=attachment.message_id)
    notify_room(room.pk, {'type': 'chat_message', 'data': serialize_message(message)})
    announce_message(room, message)
    return JsonResponse({'success': True, 'id': message.pk})


def _file_response(path, content_type):
    try:
        response = FileResponse(default_storage.open(path), content_type=content_type)
    except FileNotFoundError:
        raise Http404 from None
    response['Content-Disposition'] = 'inline'
    # Even if a browser opened the file as a document, it could not run anything.
    response['Content-Security-Policy'] = "default-src 'none'; sandbox"
    response['Cross-Origin-Resource-Policy'] = 'same-origin'
    # The key never changes its content; keep it in this browser only.
    response.browser_cache_seconds = 7 * 24 * 3600
    return response


@login_required
@require_safe
def attachment_file(request, key):
    attachment = get_object_or_404(
        Attachment.objects.filter(message__room__in=ChatRoom.objects.visible_to(request.user)),
        key=key,
    )
    return _file_response(attachment.path, attachment.content_type)


@login_required
@require_safe
def avatar_file(request, key):
    get_object_or_404(UserProfile, avatar_key=key)
    return _file_response(f'avatars/{key}', 'image/webp')


@permission_required('chat.view_messagereport', raise_exception=True)
@require_safe
def report_evidence(request, report_id):
    """Moderators of the platform can see a reported file even after its deletion."""
    report = get_object_or_404(MessageReport, pk=parse_id(report_id))
    if not report.attachment_key:
        raise Http404
    path = Attachment(key=report.attachment_key).path
    try:
        with default_storage.open(path) as stored:
            head = stored.read(12)
    except FileNotFoundError:
        raise Http404 from None
    return _file_response(path, 'image/webp' if head[:4] == b'RIFF' else voice_type(head))


def replace_avatar(profile, upload):
    """Store a new avatar, or remove the current one when upload is None."""
    previous = profile.avatar_key
    profile.avatar_key = ''
    if upload is not None:
        if upload.size > MAX_IMAGE_BYTES:
            raise UploadError('Imaginea poate avea cel mult 8 MB.')
        data, _, _ = encode_image(upload, AVATAR_SIDE, square=True)
        profile.avatar_key = new_file_key()
        default_storage.save(f'avatars/{profile.avatar_key}', ContentFile(data))
    profile.save(update_fields=['avatar_key'])
    if previous:
        default_storage.delete(f'avatars/{previous}')


@receiver(post_delete, sender=Attachment)
def remove_attachment_file(sender, instance, **kwargs):
    # A file under review stays until the report is resolved and purged.
    if not MessageReport.objects.filter(attachment_key=instance.key).exists():
        transaction.on_commit(lambda: default_storage.delete(instance.path))


@receiver(post_delete, sender=MessageReport)
def remove_evidence_file(sender, instance, **kwargs):
    key = instance.attachment_key
    if key and not Attachment.objects.filter(key=key).exists() and \
            not MessageReport.objects.filter(attachment_key=key).exists():
        transaction.on_commit(lambda: default_storage.delete(Attachment(key=key).path))


@receiver(post_delete, sender=UserProfile)
def remove_avatar_file(sender, instance, **kwargs):
    if instance.avatar_key:
        transaction.on_commit(lambda: default_storage.delete(f'avatars/{instance.avatar_key}'))

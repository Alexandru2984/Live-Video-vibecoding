import json
import re
import tempfile
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from asgiref.sync import async_to_sync, sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser, Permission, User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from PIL import Image

import chat.live
from chat import board, commands, games, uploads
from chat.groups import room_group_name
from chat.models import (
    Attachment, ChatRoom, Game, Message, MessageReport, Notification, Poll, RoomSanction,
    UserBlock, UserProfile,
)
from chat.tests.test_consumers import SocketTestCase, application, drain

WEBM = b'\x1aE\xdf\xa3' + b'\0' * 64


def picture(size=(40, 30), kind='JPEG', **options):
    output = BytesIO()
    Image.new('RGB', size, '#d14a2f').save(output, kind, **options)
    return SimpleUploadedFile('poza.jpg', output.getvalue(), content_type='image/jpeg')


class CommandTests(SimpleTestCase):
    def test_results_are_generated_within_bounds(self):
        with mock.patch.object(commands._random, 'randint', side_effect=lambda low, high: high):
            self.assertEqual(commands.run_command('/roll 2d6'), '🎲 2d6: 6 + 6 = 12')
            self.assertEqual(commands.run_command('/roll'), '🎲 1d6: 6')
            self.assertIn('10d100', commands.run_command('/roll 99d999'))
        self.assertIn(commands.run_command('/flip'), ('🪙 Cap', '🪙 Pajură'))
        self.assertIn('Dintre a, b: ', commands.run_command('/alege a, b'))

    def test_other_text_is_left_alone(self):
        for text in ('salut', '/roll abc', '/alege unu', '/oracol', '🎲 1d6: 6', '/me doarme'):
            self.assertIsNone(commands.run_command(text), text)


class GameRuleTests(TestCase):
    def setUp(self):
        self.host, self.guest, self.other = (
            User.objects.create_user(name) for name in ('host', 'guest', 'other'))
        self.room = ChatRoom.objects.create(name='joc')

    def start(self, kind):
        return games.create_game(self.room, self.host, kind).game.pk

    def test_xo_enforces_turns_and_detects_the_winner(self):
        game = self.start(Game.Kind.XO)
        self.assertIsNone(games.play(self.room, self.host, game, 9))
        self.assertIsNone(games.play(self.room, self.host, game, True))
        self.assertEqual(games.play(self.room, self.host, game, 0).board, '1........')
        self.assertIsNone(games.play(self.room, self.host, game, 1))
        self.assertIsNone(games.play(self.room, self.guest, game, 0))
        self.assertEqual(games.play(self.room, self.guest, game, 3).guest, self.guest)
        self.assertIsNone(games.play(self.room, self.other, game, 4))
        games.play(self.room, self.host, game, 1)
        games.play(self.room, self.guest, game, 4)
        final = games.play(self.room, self.host, game, 2)
        self.assertEqual((final.result, games.serialize_game(final)['line']), (1, [0, 1, 2]))
        self.assertIsNone(games.play(self.room, self.guest, game, 5))

    def test_four_pieces_fall_and_full_columns_are_refused(self):
        game = self.start(Game.Kind.FOUR)
        for _ in range(3):
            self.assertIsNotNone(games.play(self.room, self.host, game, 0))
            self.assertIsNotNone(games.play(self.room, self.guest, game, 0))
        self.assertEqual(Game.objects.get(pk=game).board[::7], '212121')
        self.assertIsNone(games.play(self.room, self.host, game, 0))

    def test_diagonal_and_draw(self):
        diagonal = ['.'] * 42
        for cell in (35, 29, 23, 17):
            diagonal[cell] = '2'
        self.assertEqual(games.winning_line(Game.Kind.FOUR, ''.join(diagonal)), [17, 23, 29, 35])
        self.assertEqual(games.winning_line(Game.Kind.XO, '121122211'), [])
        # A row may not continue on the next one.
        self.assertEqual(games.winning_line(Game.Kind.XO, '.111.....'), [])

    def test_games_of_other_rooms_are_unreachable(self):
        game = self.start(Game.Kind.XO)
        elsewhere = ChatRoom.objects.create(name='alta')
        self.assertIsNone(games.play(elsewhere, self.host, game, 0))


class BoardTests(SimpleTestCase):
    def setUp(self):
        board._boards.clear()

    def test_only_bounded_strokes_are_accepted(self):
        valid = {'color': 'ink', 'width': 5, 'points': [0, 0, 1000, 1000]}
        self.assertIsNotNone(board.parse_stroke(valid))
        for change in ({'color': 'url(x)'}, {'width': 900}, {'points': [1]}, {'points': [1, 2, 3]},
                       {'points': [0, 1001]}, {'points': [0, -1]}, {'points': [0.5, 1]},
                       {'points': [True, 1]}, {'points': 'abcd'}, {'points': [1, 1] * 121},
                       {'color': []}, {'width': [5]}):
            self.assertIsNone(board.parse_stroke(valid | change), change)

    def test_memory_is_bounded_and_undo_is_personal(self):
        stroke = board.parse_stroke({'color': 'red', 'width': 2, 'points': [1, 1, 2, 2]})
        for number in range(board.MAX_STROKES + 5):
            board.add_stroke(1, f's{number}', number % 2, stroke)
        self.assertEqual(len(board.snapshot(1)), board.MAX_STROKES)
        last_of_zero = board.MAX_STROKES + 4
        self.assertEqual(board.undo_stroke(1, 0), f's{last_of_zero}')
        self.assertIsNone(board.undo_stroke(1, 99))
        for room in range(board.MAX_BOARDS + 3):
            board.add_stroke(room + 10, 'x', 1, stroke)
        self.assertEqual(len(board._boards), board.MAX_BOARDS)


class MediaTestCase(TestCase):
    def setUp(self):
        cache.clear()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = override_settings(MEDIA_ROOT=directory.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.media = Path(directory.name)
        self.ana = User.objects.create_user('ana')
        self.radu = User.objects.create_user('radu')
        self.room = ChatRoom.objects.create(name='poze', owner=self.ana, is_private=True)
        self.room.members.add(self.ana, self.radu)
        self.client.force_login(self.ana)

    def upload(self, file, kind='image', **fields):
        return self.client.post('/room/poze/upload/', {'file': file, 'kind': kind, **fields})

    def files(self):
        return [path for path in self.media.rglob('*') if path.is_file()]


class UploadTests(MediaTestCase):
    def test_image_is_reencoded_without_metadata_and_served_only_to_the_room(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # rotated by the camera
        exif[0x010F] = 'SecretCamera'
        response = self.upload(picture((2400, 1200), exif=exif), caption='La munte')
        self.assertEqual(response.status_code, 200, response.content)
        attachment = Attachment.objects.get()
        self.assertEqual((attachment.width, attachment.height), (800, 1600))
        self.assertEqual(attachment.message.content, 'La munte')
        served = self.client.get(attachment.serialize()['url'])
        body = b''.join(served.streaming_content)
        self.assertNotIn(b'SecretCamera', body)
        self.assertEqual(Image.open(BytesIO(body)).format, 'WEBP')
        self.assertEqual(served['X-Content-Type-Options'], 'nosniff')
        self.assertIn('sandbox', served['Content-Security-Policy'])
        self.assertIn('private', served['Cache-Control'])
        self.assertNotIn('public', served['Cache-Control'])

        self.client.force_login(User.objects.create_user('strain'))
        self.assertEqual(self.client.get(f'/files/{attachment.key}/').status_code, 404)
        self.assertEqual(self.upload(picture()).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(f'/files/{attachment.key}/').status_code, 302)

    def test_transparent_palette_and_animated_images_are_supported(self):
        for mode, kind in (('P', 'GIF'), ('LA', 'PNG'), ('I;16', 'PNG'), ('CMYK', 'JPEG')):
            output = BytesIO()
            Image.new(mode, (30, 20)).save(output, kind)
            response = self.upload(SimpleUploadedFile('x', output.getvalue()))
            self.assertEqual(response.status_code, 200, (mode, response.content))

    def test_disguised_and_oversized_files_are_refused(self):
        page = SimpleUploadedFile('x.png', b'<script>alert(1)</script>', 'image/png')
        self.assertEqual(self.upload(page).status_code, 400)
        self.assertEqual(self.upload(page, kind='voice').status_code, 400)
        self.assertEqual(self.upload(picture(), kind='text').status_code, 400)
        with mock.patch.object(uploads, 'MAX_JPEG_PIXELS', 1000):
            self.assertEqual(self.upload(picture()).status_code, 400)
        with mock.patch.object(uploads, 'MAX_IMAGE_BYTES', 100):
            self.assertEqual(self.upload(picture()).status_code, 400)
        with mock.patch.object(uploads, 'MAX_VOICE_BYTES', len(WEBM) - 1):
            voice = SimpleUploadedFile('v.webm', WEBM, 'audio/webm')
            self.assertEqual(self.upload(voice, kind='voice', duration=3).status_code, 400)
        # Progressive files are buffered whole while decoding, so they have a lower limit.
        self.assertEqual(
            self.upload(picture((4100, 3000), progressive=True)).status_code, 400)
        self.assertEqual(self.upload(picture((2500, 1700), 'WEBP')).status_code, 400)
        with mock.patch.object(uploads, 'MIN_FREE_BYTES', 1 << 62):
            self.assertEqual(self.upload(picture()).status_code, 503)
        with override_settings(UPLOAD_QUOTA_BYTES=0):
            self.assertEqual(self.upload(picture()).status_code, 413)
        self.assertEqual((self.files(), Message.objects.count()), ([], 0))

    def test_voice_message_keeps_a_fixed_type(self):
        response = self.upload(
            SimpleUploadedFile('x', WEBM, 'text/html'), kind='voice', duration='9999')
        self.assertEqual(response.status_code, 200, response.content)
        attachment = Attachment.objects.get()
        self.assertEqual((attachment.content_type, attachment.duration), ('audio/webm', 180))
        self.assertEqual(self.client.get(f'/files/{attachment.key}/')['Content-Type'], 'audio/webm')

    def test_muted_member_cannot_upload(self):
        self.client.force_login(self.radu)
        RoomSanction.objects.create(
            room=self.room, user=self.radu, kind=RoomSanction.Kind.MUTE, created_by=self.ana)
        self.assertEqual(self.upload(picture()).status_code, 400)
        self.assertEqual(self.files(), [])

    def test_file_is_removed_with_message_room_or_account(self):
        for remove in (lambda: Message.objects.all().delete(), self.ana.delete):
            self.upload(picture())
            self.assertEqual(len(self.files()), 1)
            with self.captureOnCommitCallbacks(execute=True):
                remove()
            self.assertEqual(self.files(), [])

    def test_history_purge_removes_files(self):
        self.upload(picture())
        Message.objects.update(timestamp=timezone.now() - timedelta(days=100))
        with self.captureOnCommitCallbacks(execute=True):
            call_command('purge_messages', '--days', '90', stdout=StringIO())
        self.assertEqual((self.files(), Attachment.objects.count()), ([], 0))

    def test_reported_file_stays_available_to_staff_until_the_report_is_removed(self):
        self.upload(picture())
        message = Message.objects.get()
        self.client.force_login(self.radu)
        self.client.post(f'/room/poze/messages/{message.pk}/report/', {'category': 'spam'})
        report = MessageReport.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            message.delete()
        self.assertEqual(len(self.files()), 1)
        evidence = f'/reports/{report.pk}/file/'
        self.assertEqual(self.client.get(evidence).status_code, 403)
        self.radu.user_permissions.add(Permission.objects.get(codename='view_messagereport'))
        self.assertEqual(self.client.get(evidence)['Content-Type'], 'image/webp')
        with self.captureOnCommitCallbacks(execute=True):
            report.delete()
        self.assertEqual(self.files(), [])

    def test_avatar_can_be_replaced_and_removed(self):
        self.client.post('/account/profile/', {'avatar': picture((500, 300))})
        first = UserProfile.objects.get(user=self.ana).avatar_key
        self.assertEqual(Image.open(self.files()[0]).size, (256, 256))
        self.assertEqual(self.client.get(f'/avatars/{first}/').status_code, 200)
        self.client.post('/account/profile/', {'avatar': picture()})
        self.assertEqual(self.client.get(f'/avatars/{first}/').status_code, 404)
        self.assertEqual(len(self.files()), 1)
        self.client.post('/account/profile/', {'remove_avatar': 'on'})
        self.assertEqual(self.files(), [])


class HistoryAndDirectoryTests(TestCase):
    def setUp(self):
        cache.clear()
        self.ana = User.objects.create_user('ana')
        self.radu = User.objects.create_user('radu')
        self.room = ChatRoom.objects.create(name='istoric', owner=self.radu, category='filme')
        self.client.force_login(self.ana)

    def fill(self, count):
        return [Message.objects.create(room=self.room, user=self.radu, content=f'm{number}')
                for number in range(count)]

    def test_around_returns_a_window_with_both_directions(self):
        messages = self.fill(80)
        data = self.client.get(f'/room/istoric/messages/?around={messages[40].pk}').json()
        ids = [message['id'] for message in data['messages']]
        self.assertIn(messages[40].pk, ids)
        self.assertEqual(ids, sorted(ids))
        self.assertTrue(data['has_more'] and data['has_newer'])
        newest = self.client.get(f'/room/istoric/messages/?around={messages[-1].pk}').json()
        self.assertFalse(newest['has_newer'])

    def test_page_queries_do_not_grow_with_messages(self):
        self.client.get('/room/istoric/')  # registers this device
        counts = []
        for extra in (3, 25):
            self.fill(extra)
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get('/room/istoric/').status_code, 200)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_categories_filter_public_rooms(self):
        ChatRoom.objects.create(name='secret', category='filme', is_private=True)
        ChatRoom.objects.create(name='alergare', category='sport')
        self.client.logout()
        page = self.client.get('/camere/filme/')
        self.assertContains(page, 'istoric')
        self.assertNotContains(page, 'secret')
        self.assertNotContains(page, 'alergare')
        self.assertContains(page, 'content="index, follow"')
        self.assertEqual(self.client.get('/camere/inexistent/').status_code, 404)

    def test_quick_switcher_hides_foreign_private_rooms(self):
        ChatRoom.objects.create(name='istoric_secret', is_private=True, owner=self.radu)
        rooms = self.client.get('/quick/?q=istoric').json()['rooms']
        self.assertEqual([room['name'] for room in rooms], ['istoric'])

    def test_activity_lists_visible_entries_and_marks_them_read(self):
        hidden = ChatRoom.objects.create(name='inchis', is_private=True, owner=self.radu)
        for room in (self.room, hidden):
            Notification.objects.create(
                user=self.ana, kind='mention',
                message=Message.objects.create(room=room, user=self.radu, content=f'în {room.name}'))
        page = self.client.get('/activity/')
        self.assertContains(page, 'în istoric')
        self.assertNotContains(page, 'în inchis')
        self.assertFalse(Notification.objects.filter(read_at=None).exists())

    def test_sitemap_lists_used_categories_and_last_activity(self):
        ChatRoom.objects.create(name='secret', category='sport', is_private=True)
        message = Message.objects.create(room=self.room, user=self.radu, content='x')
        Message.objects.filter(pk=message.pk).update(
            timestamp=datetime(2026, 3, 4, 12, tzinfo=UTC))
        namespace = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
        tree = ElementTree.fromstring(self.client.get('/sitemap.xml').content)
        dates = {url.findtext('s:loc', namespaces=namespace):
                 url.findtext('s:lastmod', namespaces=namespace)
                 for url in tree.findall('s:url', namespace)}
        origin = 'https://video.micutu.com'
        self.assertEqual(dates[f'{origin}/room/istoric/'], '2026-03-04')
        self.assertIn(f'{origin}/camere/filme/', dates)
        self.assertNotIn(f'{origin}/camere/sport/', dates)

    def test_structured_data_is_valid_json(self):
        ChatRoom.objects.create(name='x', description='"</script><b>\'\\')
        self.client.logout()
        for path in ('/', '/camere/filme/', '/room/x/', '/help/'):
            page = self.client.get(path).content.decode()
            blocks = re.findall(
                r'<script type="application/ld\+json"[^>]*>(.*?)</script>', page, re.DOTALL)
            self.assertTrue(blocks, path)
            for block in blocks:
                self.assertEqual(json.loads(block)['@context'], 'https://schema.org')

    def test_invitation_form_sends_an_origin(self):
        # "no-referrer" makes browsers post "Origin: null", which CSRF protection rejects.
        response = self.client.get('/join/invalid/')
        self.assertEqual(response['Referrer-Policy'], 'same-origin')


class LiveFeatureTests(SocketTestCase):
    def setUp(self):
        super().setUp()
        chat.live._inbox_sockets.clear()
        board._boards.clear()

    async def inbox(self, user):
        socket = WebsocketCommunicator(application(), '/ws/inbox/')
        socket.scope['user'] = user
        connected, code = await socket.connect()
        return socket, connected, code

    def test_inbox_requires_an_account(self):
        async def body():
            _, connected, code = await self.inbox(AnonymousUser())
            self.assertEqual((connected, code), (False, 4401))
        async_to_sync(body)()

    def test_mention_and_reply_reach_the_inbox_once(self):
        parent = Message.objects.create(room=self.room, user=self.john, content='întrebare')

        async def body():
            inbox, _, _ = await self.inbox(self.john)
            ana, _, _ = await self._connect(self.ana)
            await ana.send_json_to({'message': 'da, @john.', 'reply_to': parent.pk})
            events = await drain(inbox)
            self.assertEqual([event['type'] for event in events], ['mention'])
            self.assertEqual(events[0]['from'], 'ana')
            await ana.send_json_to({'message': 'fără legătură, mail@john.ro'})
            self.assertEqual(await drain(inbox), [])
            await ana.disconnect()
            await inbox.disconnect()
        async_to_sync(body)()
        self.assertEqual(Notification.objects.get().user, self.john)

    def test_blocked_sender_and_private_room_do_not_notify(self):
        UserBlock.objects.create(blocker=self.john, blocked=self.ana)
        maria = User.objects.create_user('maria')
        vault = ChatRoom.objects.create(name='vault', is_private=True, owner=self.ana)

        async def body():
            blocked, _, _ = await self.inbox(self.john)
            outsider, _, _ = await self.inbox(maria)
            for room in ('general', vault.name):
                ana, _, _ = await self._connect(self.ana, room=room)
                await ana.send_json_to({'message': '@john @maria'})
                await drain(ana)
                await ana.disconnect()
            self.assertEqual(await drain(blocked), [])
            self.assertEqual([event['room'] for event in await drain(outsider)], ['general'])
            await blocked.disconnect()
            await outsider.disconnect()
        async_to_sync(body)()

    def test_direct_message_and_call_ring_the_other_person(self):
        low, high = sorted((self.ana, self.john), key=lambda user: user.pk)
        ChatRoom.objects.create(name='dm_x', is_private=True, dm_user_low=low, dm_user_high=high)

        async def body():
            inbox, _, _ = await self.inbox(self.john)
            ana, _, _ = await self._connect(self.ana, room='dm_x')
            await ana.send_json_to({'message': 'ești?'})
            await ana.send_json_to({'type': 'call_join'})
            events = await drain(inbox)
            self.assertEqual([event['type'] for event in events], ['room', 'call'])
            self.assertTrue(all(event['direct'] for event in events))
            await ana.disconnect()
            await inbox.disconnect()
        async_to_sync(body)()

    def test_generated_result_cannot_be_forged_or_edited(self):
        async def body():
            ana, _, _ = await self._connect(self.ana)
            await ana.send_json_to({'message': '/roll 1d6'})
            await ana.send_json_to({'message': '🎲 1d6: 6', 'kind': 'roll'})
            sent = [event for event in await drain(ana) if event['type'] == 'message']
            self.assertEqual([event['kind'] for event in sent], ['roll', 'text'])
            await ana.send_json_to({
                'type': 'edit_message', 'id': sent[0]['id'], 'message': '🎲 1d6: 6'})
            self.assertEqual(await drain(ana), [])
            await ana.disconnect()
        async_to_sync(body)()

    def test_poll_and_game_are_part_of_the_conversation(self):
        async def body():
            ana, _, _ = await self._connect(self.ana)
            john, _, _ = await self._connect(self.john)
            await ana.send_json_to({'type': 'create_poll', 'question': 'Ce?', 'options': ['a', 'b']})
            await ana.send_json_to({'type': 'create_game', 'kind': 'xo'})
            await ana.send_json_to({'type': 'create_game', 'kind': 'sah'})
            sent = [event for event in await drain(john) if event['type'] == 'message']
            self.assertEqual([event['kind'] for event in sent], ['poll', 'game'])
            self.assertEqual(sent[0]['poll']['question'], 'Ce?')
            game = sent[1]['game']['id']
            await ana.send_json_to({'type': 'play_game', 'id': game, 'cell': 4})
            update = [event for event in await drain(john) if event['type'] == 'game_update']
            self.assertEqual(update[0]['game']['board'], '....1....')
            for cell in ([], 'x', -1, 1.5):
                await john.send_json_to({'type': 'play_game', 'id': game, 'cell': cell})
            boards = [event['game']['board'] for event in await drain(ana)
                      if event['type'] == 'game_update']
            self.assertTrue(all(state == '....1....' for state in boards))
            await ana.disconnect()
            await john.disconnect()
        async_to_sync(body)()
        self.assertEqual(Poll.objects.get().message.kind, Message.Kind.POLL)

    def test_board_is_shared_only_with_viewers_and_dropped_when_empty(self):
        async def body():
            ana, _, _ = await self._connect(self.ana)
            john, _, _ = await self._connect(self.john)
            stroke = {'type': 'board_stroke', 'color': 'ink', 'width': 5, 'points': [1, 1, 9, 9]}
            await ana.send_json_to(stroke)  # ignored: the board is not open
            await ana.send_json_to({'type': 'board_open'})
            await ana.send_json_to(stroke)
            await drain(ana)
            self.assertFalse(any(e['type'].startswith('board') for e in await drain(john)))
            await john.send_json_to({'type': 'board_open'})
            state = [event for event in await drain(john) if event['type'] == 'board'][0]
            self.assertEqual([item['points'] for item in state['strokes']], [[1, 1, 9, 9]])
            await john.send_json_to({'type': 'board_clear'})
            self.assertTrue(any(e['type'] == 'error' for e in await drain(john)))
            await ana.disconnect()
            await john.disconnect()
            self.assertEqual(board.snapshot(self.room.pk), [])
        async_to_sync(body)()

    def test_call_state_and_reactions_stay_inside_the_call(self):
        async def body():
            ana, _, _ = await self._connect(self.ana)
            john, _, _ = await self._connect(self.john)
            await drain(john)
            await ana.send_json_to({'type': 'call_state', 'audio': True})
            await ana.send_json_to({'type': 'call_reaction', 'emoji': '🔥'})
            self.assertEqual(await drain(john), [])
            await ana.send_json_to({'type': 'call_join'})
            await ana.send_json_to({'type': 'call_state', 'audio': True, 'video': 'da'})
            await ana.send_json_to({'type': 'call_reaction', 'emoji': '<b>'})
            events = {event['type']: event for event in await drain(john)}
            self.assertEqual(set(events), {'call_join', 'call_state'})
            self.assertEqual((events['call_state']['audio'], events['call_state']['video']),
                             (True, False))
            await ana.disconnect()
            await john.disconnect()
        async_to_sync(body)()

    def test_muted_person_leaves_the_call_and_cannot_return(self):
        async def body():
            ana, _, _ = await self._connect(self.ana)
            await ana.send_json_to({'type': 'call_join'})
            await drain(ana)
            await sync_to_async(RoomSanction.objects.create)(
                room=self.room, user=self.ana, kind=RoomSanction.Kind.MUTE)
            await get_channel_layer().group_send(
                room_group_name(self.room.pk), {'type': 'member_muted', 'username': 'ana'})
            self.assertIn('call_denied', [event['type'] for event in await drain(ana)])
            await ana.send_json_to({'type': 'call_join'})
            self.assertEqual([event['type'] for event in await drain(ana)], ['call_denied'])
            await ana.disconnect()
        async_to_sync(body)()

    def test_read_receipt_respects_the_preference(self):
        low, high = sorted((self.ana, self.john), key=lambda user: user.pk)
        room = ChatRoom.objects.create(
            name='dm_y', is_private=True, dm_user_low=low, dm_user_high=high)
        messages = [Message.objects.create(room=room, user=self.ana, content=str(number))
                    for number in range(2)]
        self.client.force_login(self.john)

        async def body():
            ana, _, _ = await self._connect(self.ana, room='dm_y')
            await drain(ana)
            await sync_to_async(self.client.post)('/room/dm_y/read/', {'id': messages[0].pk})
            events = await drain(ana)
            self.assertEqual([(event['type'], event['id']) for event in events],
                             [('read_receipt', messages[0].pk)])
            await sync_to_async(UserProfile.objects.create)(
                user=self.john, send_read_receipts=False)
            await sync_to_async(self.client.post)('/room/dm_y/read/', {'id': messages[1].pk})
            self.assertEqual(await drain(ana), [])
            await ana.disconnect()
        async_to_sync(body)()
        self.client.force_login(self.ana)
        page = self.client.get('/room/dm_y/').content.decode()
        config = json.loads(page.split('id="room-config" type="application/json">')[1]
                            .split('</script>')[0])
        self.assertEqual(config['otherRead'], 0)

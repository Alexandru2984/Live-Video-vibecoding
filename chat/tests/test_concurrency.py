"""Races on a SQLite file with production's settings.

The normal test database lives in memory, where threads share one lock model that
production does not have. Run these with a file:

    DJANGO_TEST_DATABASE_PATH=/tmp/video-test.sqlite3 python manage.py test chat.tests.test_concurrency

The upload quota also runs on PostgreSQL, with DJANGO_TEST_POSTGRES_HOST and psycopg.
"""

import tempfile
import threading
from functools import partial
from pathlib import Path

import pyotp
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from chat import two_factor
from chat.games import create_game, play
from chat.models import ChatRoom, Game, RecoveryCode, TwoFactor

User = get_user_model()
WORKERS = 8


def together(*calls):
    """Runs the calls at the same moment on their own connections; returns the results in order."""
    barrier = threading.Barrier(len(calls))
    results = [None] * len(calls)

    def run(index, call):
        try:
            connection.ensure_connection()
            barrier.wait(timeout=30)
            results[index] = call()
        except Exception as error:
            results[index] = error
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    errors = [result for result in results if isinstance(result, Exception)]
    if errors:
        raise AssertionError(f'{len(errors)} of {len(calls)} calls failed') from errors[0]
    return results


class RaceTestCase(TransactionTestCase):
    def setUp(self):
        if connection.vendor == 'sqlite' and connection.is_in_memory_db():
            self.skipTest('needs DJANGO_TEST_DATABASE_PATH')
        cache.clear()
        self.host = User.objects.create_user('host')
        self.players = [User.objects.create_user(f'player{n}') for n in range(WORKERS)]
        self.room = ChatRoom.objects.create(name='race', owner=self.host)


class UploadQuotaTests(RaceTestCase):
    """Also runs on PostgreSQL, so the limit does not depend on SQLite's single writer."""

    SIZE = 1000

    def setUp(self):
        super().setUp()
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.media = Path(media.name)
        overrides = override_settings(MEDIA_ROOT=self.media)
        overrides.enable()
        self.addCleanup(overrides.disable)

    def upload(self, client):
        voice = b'OggS' + b'\0' * (self.SIZE - 4)
        return client.post(reverse('chat:room_upload', args=[self.room.name]), {
            'kind': 'voice', 'duration': '3', 'file': SimpleUploadedFile('voice.ogg', voice),
        }).status_code

    def signed_in(self, user):
        client = Client()
        client.force_login(user)
        return client

    def test_parallel_uploads_stay_under_the_quota(self):
        clients = [self.signed_in(self.host) for _ in range(WORKERS)]
        # Room for three files and a half, of which one is stored already.
        with override_settings(UPLOAD_QUOTA_BYTES=self.SIZE * 7 // 2):
            self.assertEqual(self.upload(clients[0]), 200)
            statuses = together(*(partial(self.upload, client) for client in clients))
        self.assertEqual(sorted(statuses), [200] * 2 + [413] * (WORKERS - 2))
        self.assertEqual(self.host.attachments.count(), 3)
        self.assertEqual(self.room.messages.count(), 3)
        files = [path for path in self.media.rglob('*') if path.is_file()]
        self.assertEqual({path.name for path in files},
                         set(self.host.attachments.values_list('key', flat=True)))

    def test_each_account_has_its_own_quota(self):
        clients = [self.signed_in(user) for user in self.players]
        with override_settings(UPLOAD_QUOTA_BYTES=self.SIZE):
            statuses = together(*(partial(self.upload, client) for client in clients))
        self.assertEqual(statuses, [200] * WORKERS)


class ConcurrencyTests(RaceTestCase):
    def new_game(self, kind=Game.Kind.XO):
        return create_game(self.room, self.host, kind).game

    def test_production_locking_is_in_use(self):
        with connection.cursor() as cursor:
            cursor.execute('PRAGMA journal_mode')
            self.assertEqual(cursor.fetchone()[0], 'wal')
        self.assertEqual(connection.transaction_mode, 'IMMEDIATE')

    def test_one_turn_accepts_one_move(self):
        for _ in range(5):
            game = self.new_game()
            moves = together(*(
                partial(play, self.room, self.host, game.pk, cell) for cell in range(WORKERS)
            ))
            game.refresh_from_db()
            self.assertEqual(sum(move is not None for move in moves), 1)
            self.assertEqual(game.board.count('1'), 1)
            self.assertEqual(game.turn, 2)

    def test_an_open_game_accepts_one_guest(self):
        for _ in range(5):
            game = self.new_game()
            joined = together(*(
                partial(play, self.room, user, game.pk, None) for user in self.players
            ))
            game.refresh_from_db()
            winners = [user for user, result in zip(self.players, joined, strict=True) if result is not None]
            self.assertEqual(winners, [game.guest])

    def test_a_recovery_code_works_once(self):
        for code in two_factor.generate_recovery_codes(self.host)[:5]:
            used = together(*[partial(two_factor.use_recovery_code, self.host, code)] * WORKERS)
            self.assertEqual(used.count(True), 1)
        self.assertEqual(RecoveryCode.objects.filter(used_at__isnull=False).count(), 5)

    def test_an_authenticator_code_works_once(self):
        factor = two_factor.start_enrolment(self.host)
        code = pyotp.TOTP(two_factor.read_secret(factor)).now()
        TwoFactor.objects.update(confirmed_at=timezone.now())
        used = together(*[partial(two_factor.verify_totp, self.host, code)] * WORKERS)
        self.assertEqual(used.count(True), 1)

    def test_both_people_open_the_same_direct_conversation(self):
        other = self.players[0]
        clients = []
        for user in (self.host, other):
            client = Client()
            client.force_login(user)
            clients.append((client, other if user == self.host else self.host))
        responses = together(*(
            lambda client=client, target=target: client.post(
                reverse('chat:start_dm', args=[target.username])).json()
            for client, target in clients * 4
        ))
        self.assertEqual(len({response['room_name'] for response in responses}), 1)
        self.assertEqual(sum(response['created'] for response in responses), 1)
        room = ChatRoom.objects.get(dm_user_low__isnull=False)
        self.assertEqual(set(room.members.all()), {self.host, other})

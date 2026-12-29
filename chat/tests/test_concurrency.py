"""Races on a SQLite file with production's settings.

The normal test database lives in memory, where threads share one lock model that
production does not have. Run these with a file:

    DJANGO_TEST_DATABASE_PATH=/tmp/video-test.sqlite3 python manage.py test chat.tests.test_concurrency
"""

import threading
from functools import partial

import pyotp
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TransactionTestCase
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


class ConcurrencyTests(TransactionTestCase):
    def setUp(self):
        if connection.is_in_memory_db():
            self.skipTest('needs DJANGO_TEST_DATABASE_PATH')
        self.host = User.objects.create_user('host')
        self.players = [User.objects.create_user(f'player{n}') for n in range(WORKERS)]
        self.room = ChatRoom.objects.create(name='race', owner=self.host)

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

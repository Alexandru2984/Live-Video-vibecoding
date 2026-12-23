import json
from html.parser import HTMLParser

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase

from chat.models import ChatRoom, Poll, PollOption

User = get_user_model()


class ScriptDataParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_poll_data = False
        self.poll_data = ''

    def handle_starttag(self, tag, attrs):
        self.in_poll_data = tag == 'script' and dict(attrs).get('id') == 'initial-polls'

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_poll_data = False

    def handle_data(self, data):
        if self.in_poll_data:
            self.poll_data += data


class PollEmbeddingSecurityTests(TestCase):
    def test_poll_markup_cannot_escape_json_script(self):
        user = User.objects.create_user('reader')
        room = ChatRoom.objects.create(name='poll_security', owner=user)
        payload = '</script><p id="poll-injection">injected</p>'
        poll = Poll.objects.create(room=room, creator=user, question=payload)
        PollOption.objects.create(poll=poll, text=payload)
        self.client.force_login(user)
        html = self.client.get('/room/poll_security/').content.decode()
        self.assertNotIn(payload, html)
        parser = ScriptDataParser()
        parser.feed(html)
        data = json.loads(parser.poll_data)
        self.assertEqual(data[0]['question'], payload)
        self.assertEqual(data[0]['options'][0]['text'], payload)


class DirectMessageSecurityTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user('alice')
        self.bob = User.objects.create_user('bob')
        self.mallory = User.objects.create_user('mallory')
        self.client.force_login(self.alice)

    def start_dm(self):
        response = self.client.post('/dm/bob/')
        self.assertEqual(response.status_code, 200)
        return ChatRoom.objects.get(name=response.json()['room_name'])

    def test_squatted_name_cannot_intercept_a_direct_conversation(self):
        low, high = sorted([self.alice.pk, self.bob.pk])
        trap = ChatRoom.objects.create(name=f'dm_{low}_{high}', owner=self.mallory)
        room = self.start_dm()
        self.assertNotEqual(room.pk, trap.pk)
        self.assertTrue(room.is_private)
        self.assertFalse(room.can_access(self.mallory))
        self.assertFalse(trap.members.filter(pk__in=[low, high]).exists())

    def test_pair_reuses_same_room_in_both_directions(self):
        room = self.start_dm()
        self.client.force_login(self.bob)
        response = self.client.post('/dm/alice/')
        self.assertEqual(response.json()['room_name'], room.name)
        self.assertEqual(room.members.count(), 2)

    def test_owner_cannot_publish_or_invite_others_to_a_dm(self):
        room = self.start_dm()
        response = self.client.post(f'/room/{room.name}/update/', {'is_private': 'false'})
        self.assertEqual(response.status_code, 403)
        room.refresh_from_db()
        self.assertTrue(room.is_private)
        self.assertEqual(self.client.post(f'/room/{room.name}/invite/').status_code, 403)
        self.assertEqual(self.client.post(f'/room/{room.name}/kick/', {'username': 'bob'}).status_code, 403)

    def test_public_room_creation_reserves_dm_names(self):
        response = self.client.post('/create/', {'room_name': 'dm_123_456'})
        self.assertFalse(response.json()['success'])
        self.assertFalse(ChatRoom.objects.filter(name='dm_123_456').exists())

    def test_injected_membership_and_old_invites_cannot_expand_a_dm(self):
        from django.core import signing
        from chat.views import INVITE_SALT
        room = self.start_dm()
        room.members.add(self.mallory)
        self.assertFalse(room.can_access(self.mallory))
        self.client.force_login(self.mallory)
        self.assertNotContains(self.client.get('/'), room.name)
        token = signing.dumps({'room_id': room.pk, 'v': room.invite_version}, salt=INVITE_SALT)
        self.assertEqual(self.client.get(f'/join/{token}/').status_code, 403)
        self.assertEqual(self.client.get(f'/room/{room.name}/messages/').status_code, 403)
        self.assertEqual(self.client.get(f'/room/{room.name}/export/').status_code, 403)

    def test_verified_legacy_history_is_preserved(self):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        migration = import_module('chat.migrations.0006_protect_direct_conversations')
        low, high = sorted([self.alice.pk, self.bob.pk])
        legacy = ChatRoom.objects.create(name=f'dm_{low}_{high}', is_private=True, owner=self.alice)
        legacy.members.add(self.alice, self.bob)
        migration.promote_verified_legacy_dms(apps, SimpleNamespace(connection=connection))
        self.assertEqual(self.start_dm().pk, legacy.pk)

    def test_dm_creation_uses_room_creation_limit(self):
        from django.core.cache import cache
        from django.test import override_settings
        cache.clear()
        try:
            with override_settings(ROOM_CREATION_RATE_LIMIT=1):
                room = self.start_dm()
                self.assertEqual(self.client.post('/dm/mallory/').status_code, 429)
                self.assertEqual(self.start_dm().pk, room.pk)
        finally:
            cache.clear()

    def test_database_rejects_publishing_a_direct_conversation(self):
        from django.db import IntegrityError, transaction
        room = self.start_dm()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ChatRoom.objects.filter(pk=room.pk).update(is_private=False)

    def test_deleting_either_participant_removes_the_dm(self):
        room = self.start_dm()
        self.bob.delete()
        self.assertFalse(ChatRoom.objects.filter(pk=room.pk).exists())


class PrivateResponseCacheTests(TestCase):
    def test_authenticated_content_is_never_stored_in_shared_or_browser_caches(self):
        user = User.objects.create_user('private_reader')
        ChatRoom.objects.create(name='private_cache', owner=user, is_private=True)
        self.client.force_login(user)
        for path in [
            '/', '/room/private_cache/', '/room/private_cache/messages/',
            '/room/private_cache/export/', '/account/profile/', '/account/export/',
            '/users/private_reader/profile/', '/ice-servers/',
        ]:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn('private', response.get('Cache-Control', ''))
                self.assertIn('no-store', response.get('Cache-Control', ''))
                self.assertIn('Cookie', response.get('Vary', ''))


class InviteConsentSecurityTests(TestCase):
    def test_invite_requires_an_explicit_csrf_protected_post(self):
        from django.core import signing
        from django.test import Client
        from chat.views import INVITE_SALT
        owner = User.objects.create_user('invite_owner')
        reader = User.objects.create_user('invite_reader')
        room = ChatRoom.objects.create(name='invite_consent', owner=owner, is_private=True)
        token = signing.dumps({'room_id': room.pk, 'v': room.invite_version}, salt=INVITE_SALT)
        path = f'/join/{token}/'
        client = Client(enforce_csrf_checks=True)
        client.force_login(reader)
        self.assertEqual(client.get(path).status_code, 200)
        self.assertFalse(room.members.filter(pk=reader.pk).exists())
        self.assertEqual(client.post(path).status_code, 403)
        self.assertFalse(room.members.filter(pk=reader.pk).exists())
        self.assertEqual(client.post(path, HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value).status_code, 302)
        self.assertTrue(room.members.filter(pk=reader.pk).exists())

    def test_invite_cannot_grant_access_to_a_recreated_room(self):
        owner = User.objects.create_user('former_owner')
        reader = User.objects.create_user('former_guest')
        room = ChatRoom.objects.create(name='reused', owner=owner, is_private=True)
        self.client.force_login(owner)
        invite = self.client.post('/room/reused/invite/').json()['invite_url']
        room.delete()
        replacement = ChatRoom.objects.create(name='reused', owner=owner, is_private=True)
        self.client.force_login(reader)
        self.assertEqual(self.client.post(invite).status_code, 404)
        self.assertFalse(replacement.can_access(reader))

    def test_kick_invalidates_preexisting_invites(self):
        owner = User.objects.create_user('kick_owner')
        reader = User.objects.create_user('kick_guest')
        room = ChatRoom.objects.create(name='kick_room', owner=owner, is_private=True)
        room.members.add(reader)
        self.client.force_login(owner)
        invite = self.client.post('/room/kick_room/invite/').json()['invite_url']
        self.assertEqual(self.client.post('/room/kick_room/kick/', {'username': reader.username}).status_code, 200)
        self.client.force_login(reader)
        self.assertRedirects(self.client.post(invite), '/')
        self.assertFalse(room.can_access(reader))


class AuthenticationBoundaryTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_direct_clients_cannot_rotate_proxy_headers_to_bypass_login_limit(self):
        from django.test import override_settings
        User.objects.create_user('login_victim', password='SecureLocalTest-2026!')
        with override_settings(LOGIN_RATE_LIMIT=1):
            self.client.post('/login/', {'username': 'missing', 'password': 'wrong'},
                             REMOTE_ADDR='203.0.113.9', HTTP_CF_CONNECTING_IP='198.51.100.1')
            self.client.post('/login/', {'username': 'login_victim', 'password': 'SecureLocalTest-2026!'},
                             REMOTE_ADDR='203.0.113.9', HTTP_CF_CONNECTING_IP='198.51.100.2')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_admin_login_has_the_same_brute_force_limit(self):
        from django.test import override_settings
        User.objects.create_user('staff_victim', password='SecureLocalTest-2026!', is_staff=True)
        with override_settings(LOGIN_RATE_LIMIT=1):
            # The admin has no credential form of its own; everything goes through /login/.
            credentials = {'username': 'staff_victim', 'password': 'SecureLocalTest-2026!'}
            direct = self.client.post('/admin/login/', credentials)
            self.assertRedirects(direct, '/login/?next=/admin/')
            self.assertNotIn('_auth_user_id', self.client.session)
            self.client.post('/login/?next=/admin/', credentials | {'password': 'wrong'})
            response = self.client.post('/login/?next=/admin/', credentials)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_untrusted_forwarded_proto_cannot_change_request_scheme(self):
        response = self.client.get('/', REMOTE_ADDR='203.0.113.9', HTTP_X_FORWARDED_PROTO='https')
        self.assertFalse(response.wsgi_request.is_secure())
        self.assertNotIn('Strict-Transport-Security', response)
        self.assertContains(response, 'href="https://video.micutu.com/"')


class CredentialWorkLimitTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.user = User.objects.create_user('limited', password='synthetic-test-password')

    def test_locked_login_never_attempts_password_verification(self):
        from django.conf import settings
        from django.core.cache import cache
        from unittest.mock import patch
        from chat.security import login_rate_keys
        from django.test import RequestFactory
        keys = login_rate_keys(RequestFactory().post('/login/', {'username': 'limited'}))
        cache.set(keys[1], settings.LOGIN_RATE_LIMIT)
        with patch('django.contrib.auth.forms.authenticate') as authenticate:
            response = self.client.post('/login/', {'username': 'limited', 'password': 'wrong'})
        self.assertContains(response, 'Prea multe încercări')
        authenticate.assert_not_called()

    def test_normalized_usernames_share_attempt_budget(self):
        from chat.security import login_rate_keys
        from django.test import RequestFactory
        factory = RequestFactory()
        normal = login_rate_keys(factory.post('/login/', {'username': 'limited'}))
        alternate = login_rate_keys(factory.post('/login/', {'username': ' ｌｉｍｉｔｅｄ '}))
        self.assertEqual(normal, alternate)

    def test_locked_password_change_never_checks_password(self):
        from django.conf import settings
        from django.core.cache import cache
        from unittest.mock import patch
        self.client.force_login(self.user)
        cache.set(f'pwchange-rl:user:{self.user.pk}', settings.LOGIN_RATE_LIMIT)
        with patch.object(User, 'check_password') as check:
            response = self.client.post('/account/password/', {
                'old_password': 'wrong', 'new_password1': 'new', 'new_password2': 'new',
            })
        self.assertContains(response, 'Prea multe încercări')
        check.assert_not_called()

    def test_profile_counts_only_public_activity(self):
        from chat.models import Message
        private = ChatRoom.objects.create(name='private_activity', is_private=True, owner=self.user)
        Message.objects.create(room=private, user=self.user, content='private')
        reader = User.objects.create_user('profile_reader')
        self.client.force_login(reader)
        response = self.client.get('/users/limited/profile/').json()
        self.assertEqual(response['message_count'], 0)

    def test_invite_log_redacts_tokens(self):
        import logging
        from chat.security import RedactInviteFilter
        record = logging.LogRecord('django.request', logging.WARNING, '', 0, 'Not Found: %s', ('/join/synthetic-token/',), None)
        RedactInviteFilter().filter(record)
        self.assertNotIn('synthetic-token', record.getMessage())


class ReplyBoundaryTests(TestCase):
    def test_corrupted_cross_room_reply_does_not_expose_private_content(self):
        from django.core.exceptions import ValidationError
        from chat.models import Message
        user = User.objects.create_user('reply_reader')
        owner = User.objects.create_user('reply_owner')
        public = ChatRoom.objects.create(name='reply_public')
        private = ChatRoom.objects.create(name='reply_private', is_private=True, owner=owner)
        secret = Message.objects.create(room=private, user=owner, content='private reply sentinel')
        reply = Message.objects.create(room=public, user=owner, content='public reply', reply_to=secret)
        with self.assertRaises(ValidationError):
            reply.clean()
        self.client.force_login(user)
        self.assertNotContains(self.client.get('/room/reply_public/'), 'private reply sentinel')
        self.assertIsNone(self.client.get('/room/reply_public/messages/').json()['messages'][0]['reply_to'])

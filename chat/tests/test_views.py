import base64
import hashlib
import hmac
import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings

from chat.models import ChatRoom, Message

User = get_user_model()

STRONG = 'Str0ng-Pass-9xQ!'


class RegistrationViewTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_get_renders(self):
        self.assertEqual(self.client.get('/register/').status_code, 200)

    def test_valid_registration_creates_user_and_logs_in(self):
        resp = self.client.post('/register/', {
            'username': 'newbie', 'email': '', 'password1': STRONG, 'password2': STRONG,
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(User.objects.filter(username='newbie').exists())
        self.assertIn('_auth_user_id', self.client.session)

    def test_weak_password_rejected(self):
        resp = self.client.post('/register/', {
            'username': 'weakling', 'password1': '123', 'password2': '123',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username='weakling').exists())

    def test_password_mismatch_rejected(self):
        resp = self.client.post('/register/', {
            'username': 'mismatch', 'password1': STRONG, 'password2': STRONG + 'x',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username='mismatch').exists())

    def test_duplicate_email_is_not_disclosed(self):
        User.objects.create_user('first', email='dup@example.com', password=STRONG)
        resp = self.client.post('/register/', {
            'username': 'second', 'email': 'dup@example.com', 'password1': STRONG, 'password2': STRONG,
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(User.objects.filter(username='second').exists())

    @override_settings(REGISTRATION_RATE_LIMIT=1)
    def test_rate_limited_per_ip(self):
        ok = self.client.post('/register/', {
            'username': 'one', 'password1': STRONG, 'password2': STRONG})
        self.assertEqual(ok.status_code, 302)
        self.client.logout()
        blocked = self.client.post('/register/', {
            'username': 'two', 'password1': STRONG, 'password2': STRONG})
        self.assertEqual(blocked.status_code, 200)
        self.assertFalse(User.objects.filter(username='two').exists())

    @override_settings(REGISTRATION_RATE_LIMIT=1)
    def test_rate_limit_ignores_spoofed_forwarded_for(self):
        ok = self.client.post('/register/', {
            'username': 'real', 'password1': STRONG, 'password2': STRONG})
        self.assertEqual(ok.status_code, 302)
        self.client.logout()
        # A forged left-most XFF entry must not mint a fresh rate-limit bucket.
        blocked = self.client.post('/register/', {
            'username': 'spoofer', 'password1': STRONG, 'password2': STRONG,
        }, HTTP_X_FORWARDED_FOR='6.6.6.6')
        self.assertEqual(blocked.status_code, 200)
        self.assertFalse(User.objects.filter(username='spoofer').exists())

    @override_settings(REGISTRATION_RATE_LIMIT=1)
    def test_rate_limit_keys_on_cloudflare_header(self):
        ok = self.client.post('/register/', {
            'username': 'first_ip', 'password1': STRONG, 'password2': STRONG,
        }, HTTP_CF_CONNECTING_IP='198.51.100.1')
        self.assertEqual(ok.status_code, 302)
        self.client.logout()
        # Same CF IP: blocked.
        self.client.post('/register/', {
            'username': 'same_ip', 'password1': STRONG, 'password2': STRONG,
        }, HTTP_CF_CONNECTING_IP='198.51.100.1')
        self.assertFalse(User.objects.filter(username='same_ip').exists())
        # Different CF IP: its own bucket.
        ok2 = self.client.post('/register/', {
            'username': 'other_ip', 'password1': STRONG, 'password2': STRONG,
        }, HTTP_CF_CONNECTING_IP='198.51.100.2')
        self.assertEqual(ok2.status_code, 302)

    @override_settings(ALLOW_REGISTRATION=False)
    def test_registration_disabled(self):
        self.assertEqual(self.client.get('/register/').status_code, 403)
        resp = self.client.post('/register/', {
            'username': 'nope', 'password1': STRONG, 'password2': STRONG})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(User.objects.filter(username='nope').exists())


@override_settings(LOGIN_RATE_LIMIT=3)
class LoginRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('victim', password=STRONG)

    def _fail(self, username='victim'):
        return self.client.post('/login/', {'username': username, 'password': 'wrong'})

    def test_failed_attempts_lock_out_even_correct_password(self):
        for _ in range(3):
            self._fail()
        resp = self.client.post('/login/', {'username': 'victim', 'password': STRONG})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertContains(resp, 'Prea multe încercări')

    def test_successful_login_not_counted(self):
        for _ in range(2):
            self._fail()
        resp = self.client.post('/login/', {'username': 'victim', 'password': STRONG})
        self.assertEqual(resp.status_code, 302)
        self.assertIn('_auth_user_id', self.client.session)


class RoomMessagesViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('reader', password=STRONG)
        self.room = ChatRoom.objects.create(name='general')
        self.msgs = [
            Message.objects.create(room=self.room, user=self.user, content=f'm{i}')
            for i in range(35)
        ]

    def test_requires_login(self):
        resp = self.client.get('/room/general/messages/')
        self.assertEqual(resp.status_code, 302)

    def test_returns_recent_page_oldest_first(self):
        self.client.force_login(self.user)
        data = self.client.get('/room/general/messages/').json()
        self.assertEqual(len(data['messages']), 30)
        self.assertTrue(data['has_more'])
        ids = [m['id'] for m in data['messages']]
        self.assertEqual(ids, sorted(ids))  # oldest-first

    def test_pagination_before(self):
        self.client.force_login(self.user)
        first = self.client.get('/room/general/messages/').json()
        oldest = first['messages'][0]['id']
        older = self.client.get(f'/room/general/messages/?before={oldest}').json()
        self.assertEqual(len(older['messages']), 5)
        self.assertFalse(older['has_more'])
        self.assertTrue(all(m['id'] < oldest for m in older['messages']))

    def test_catchup_after(self):
        self.client.force_login(self.user)
        pivot = self.msgs[2].id  # 32 newer messages exist past this one
        page = self.client.get(f'/room/general/messages/?after={pivot}').json()
        self.assertEqual(len(page['messages']), 30)
        self.assertTrue(page['has_more'])
        ids = [m['id'] for m in page['messages']]
        self.assertEqual(ids, sorted(ids))  # oldest-first
        self.assertTrue(all(i > pivot for i in ids))

        rest = self.client.get(f'/room/general/messages/?after={ids[-1]}').json()
        self.assertEqual(len(rest['messages']), 2)
        self.assertFalse(rest['has_more'])

    def test_invalid_cursors_return_bad_request(self):
        self.client.force_login(self.user)
        for cursor in ('²', '9' * 50, str(2**63), '-1', '0'):
            with self.subTest(cursor=cursor):
                self.assertEqual(self.client.get('/room/general/messages/', {'before': cursor}).status_code, 400)

    def test_messages_include_iso_timestamp(self):
        self.client.force_login(self.user)
        data = self.client.get('/room/general/messages/').json()
        self.assertIn('iso', data['messages'][0])
        self.assertIn('T', data['messages'][0]['iso'])


class CreateRoomViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('maker', password=STRONG)

    def test_get_not_allowed(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/create/').status_code, 405)

    def test_requires_login(self):
        self.assertEqual(self.client.post('/create/', {'room_name': 'x'}).status_code, 302)

    def test_creates_room(self):
        self.client.force_login(self.user)
        data = self.client.post('/create/', {'room_name': 'lounge'}).json()
        self.assertTrue(data['success'])
        self.assertTrue(ChatRoom.objects.filter(name='lounge').exists())

    def test_rejects_invalid_name(self):
        self.client.force_login(self.user)
        for bad in ('bad name!', 'café', 'москва', '___'):
            data = self.client.post('/create/', {'room_name': bad}).json()
            self.assertFalse(data['success'], f'Expected {bad!r} to be rejected')
            self.assertFalse(ChatRoom.objects.filter(name=bad).exists())

    def test_rejects_duplicate(self):
        ChatRoom.objects.create(name='dup')
        self.client.force_login(self.user)
        data = self.client.post('/create/', {'room_name': 'dup'}).json()
        self.assertFalse(data['success'])

    @override_settings(ROOM_CREATION_RATE_LIMIT=2)
    def test_room_creation_rate_limited(self):
        cache.clear()
        self.client.force_login(self.user)
        for name in ('r1', 'r2'):
            self.assertTrue(self.client.post('/create/', {'room_name': name}).json()['success'])
        data = self.client.post('/create/', {'room_name': 'r3'}).json()
        self.assertFalse(data['success'])
        self.assertFalse(ChatRoom.objects.filter(name='r3').exists())


class PrivateRoomTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user('owner', password=STRONG)
        self.stranger = User.objects.create_user('stranger', password=STRONG)

    def _create_private(self):
        self.client.force_login(self.owner)
        data = self.client.post('/create/', {
            'room_name': 'secret', 'is_private': 'on',
        }).json()
        self.assertTrue(data['success'])
        return ChatRoom.objects.get(name='secret')

    def test_private_room_hidden_from_non_members(self):
        self._create_private()
        self.client.force_login(self.stranger)
        resp = self.client.get('/')
        self.assertNotContains(resp, 'secret')

    def test_private_room_listed_for_owner_and_members(self):
        room = self._create_private()
        self.assertContains(self.client.get('/'), 'secret')
        room.members.add(self.stranger)
        self.client.force_login(self.stranger)
        self.assertContains(self.client.get('/'), 'secret')

    def test_private_room_page_redirects_non_members(self):
        self._create_private()
        self.client.force_login(self.stranger)
        resp = self.client.get('/room/secret/')
        self.assertRedirects(resp, '/')
        self.assertEqual(
            self.client.get('/room/secret/messages/').status_code, 403)

    def test_public_room_remains_open(self):
        self.client.force_login(self.owner)
        self.client.post('/create/', {'room_name': 'agora'})
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get('/room/agora/').status_code, 200)

    def test_invite_flow(self):
        self._create_private()
        invite = self.client.post('/room/secret/invite/').json()
        self.assertTrue(invite['success'])

        self.client.force_login(self.stranger)
        resp = self.client.get(invite['invite_url'])
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ChatRoom.objects.get(name='secret').members.filter(pk=self.stranger.pk).exists())
        resp = self.client.post(invite['invite_url'])
        self.assertRedirects(resp, '/room/secret/')
        self.assertTrue(
            ChatRoom.objects.get(name='secret').members.filter(pk=self.stranger.pk).exists())

    def test_invite_only_for_owner(self):
        room = self._create_private()
        room.members.add(self.stranger)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post('/room/secret/invite/').status_code, 403)

    def test_bad_invite_token_rejected(self):
        self._create_private()
        self.client.force_login(self.stranger)
        resp = self.client.get('/join/forged-token/')
        self.assertRedirects(resp, '/')
        self.assertFalse(
            ChatRoom.objects.get(name='secret').members.filter(pk=self.stranger.pk).exists())

    def test_delete_room_owner_only(self):
        self._create_private()
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post('/room/secret/delete/').status_code, 403)
        self.client.force_login(self.owner)
        data = self.client.post('/room/secret/delete/').json()
        self.assertTrue(data['success'])
        self.assertFalse(ChatRoom.objects.filter(name='secret').exists())

    def test_revoke_invite_invalidates_existing_link(self):
        self._create_private()
        invite = self.client.post('/room/secret/invite/').json()
        self.assertTrue(invite['success'])

        # Stranger cannot revoke invites.
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post('/room/secret/invite/revoke/').status_code, 403)

        # Owner revokes invites.
        self.client.force_login(self.owner)
        rev = self.client.post('/room/secret/invite/revoke/').json()
        self.assertTrue(rev['success'])
        self.assertEqual(rev['invite_version'], 2)

        # Old invite link is now rejected.
        self.client.force_login(self.stranger)
        resp = self.client.get(invite['invite_url'])
        self.assertRedirects(resp, '/')
        self.assertFalse(
            ChatRoom.objects.get(name='secret').members.filter(pk=self.stranger.pk).exists())

    def test_kick_member_and_update_room(self):
        room = self._create_private()
        room.members.add(self.stranger)

        # Stranger cannot kick or update.
        self.client.force_login(self.stranger)
        self.assertEqual(
            self.client.post('/room/secret/kick/', {'username': 'owner'}).status_code, 403)
        self.assertEqual(
            self.client.post('/room/secret/update/', {'description': 'hack'}).status_code, 403)

        # Owner kicks stranger and updates description.
        self.client.force_login(self.owner)
        kick = self.client.post('/room/secret/kick/', {'username': 'stranger'}).json()
        self.assertTrue(kick['success'])
        self.assertFalse(room.members.filter(pk=self.stranger.pk).exists())

        upd = self.client.post(
            '/room/secret/update/', {'description': 'Camera noua', 'is_private': 'on'},
        ).json()
        self.assertTrue(upd['success'])
        room.refresh_from_db()
        self.assertEqual(room.description, 'Camera noua')


class RoomSearchViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('searcher', password=STRONG)
        self.room = ChatRoom.objects.create(name='general')
        Message.objects.create(room=self.room, user=self.user, content='Salutare tuturor!')
        Message.objects.create(room=self.room, user=self.user, content='Python si Django Channels')

    def test_search_finds_matching_messages(self):
        self.client.force_login(self.user)
        data = self.client.get('/room/general/search/?q=django').json()
        self.assertEqual(len(data['messages']), 1)
        self.assertIn('Django', data['messages'][0]['message'])

    def test_search_ignores_short_query(self):
        self.client.force_login(self.user)
        data = self.client.get('/room/general/search/?q=a').json()
        self.assertEqual(data['messages'], [])


class AccountManagementTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('selfsvc', password=STRONG)

    def test_password_change_requires_login(self):
        self.assertEqual(self.client.get('/account/password/').status_code, 302)

    def test_password_change_flow(self):
        self.client.force_login(self.user)
        new = STRONG + 'nou1!'
        resp = self.client.post('/account/password/', {
            'old_password': STRONG, 'new_password1': new, 'new_password2': new,
        })
        self.assertEqual(resp.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new))
        # Session survives the change (auth hash updated by the view).
        self.assertIn('_auth_user_id', self.client.session)

    def test_password_change_rejects_wrong_old_password(self):
        self.client.force_login(self.user)
        resp = self.client.post('/account/password/', {
            'old_password': 'wrong', 'new_password1': STRONG, 'new_password2': STRONG,
        })
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(STRONG))

    def test_delete_account_requires_correct_password(self):
        self.client.force_login(self.user)
        resp = self.client.post('/account/delete/', {'password': 'wrong'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(User.objects.filter(username='selfsvc').exists())

    def test_delete_account_removes_user_and_messages(self):
        room = ChatRoom.objects.create(name='general')
        priv = ChatRoom.objects.create(name='myvault', owner=self.user, is_private=True)
        Message.objects.create(room=room, user=self.user, content='bye')
        self.client.force_login(self.user)
        resp = self.client.post('/account/delete/', {'password': STRONG})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(User.objects.filter(username='selfsvc').exists())
        self.assertFalse(ChatRoom.objects.filter(pk=priv.pk).exists())
        self.assertEqual(Message.objects.count(), 0)
        self.assertNotIn('_auth_user_id', self.client.session)

    @override_settings(LOGIN_RATE_LIMIT=2)
    def test_delete_account_rate_limited(self):
        self.client.force_login(self.user)
        for _ in range(2):
            self.client.post('/account/delete/', {'password': 'wrong'})
        resp = self.client.post('/account/delete/', {'password': STRONG})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(User.objects.filter(username='selfsvc').exists())
        self.assertContains(resp, 'Prea multe încercări')

    @override_settings(LOGIN_RATE_LIMIT=2)
    def test_password_change_rate_limited(self):
        self.client.force_login(self.user)
        new = STRONG + 'nou1!'
        for _ in range(2):
            self.client.post('/account/password/', {
                'old_password': 'wrong', 'new_password1': new, 'new_password2': new,
            })
        resp = self.client.post('/account/password/', {
            'old_password': STRONG, 'new_password1': new, 'new_password2': new,
        })
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(STRONG))
        self.assertContains(resp, 'Prea multe încercări')


class HealthzTests(TestCase):
    def test_healthz_ok_without_auth(self):
        resp = self.client.get('/healthz')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['status'], 'ok')


class ErrorPageTests(TestCase):
    def test_custom_404_rendered(self):
        resp = self.client.get('/no-such-page/')
        self.assertEqual(resp.status_code, 404)
        self.assertIn('Pagina nu există', resp.content.decode())


class ServiceWorkerViewTests(TestCase):
    def test_served_at_root_scope_with_js_content_type(self):
        resp = self.client.get('/sw.js')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/javascript')
        self.assertEqual(resp['Cache-Control'], 'no-cache, no-store, must-revalidate')
        self.assertEqual(resp['Service-Worker-Allowed'], '/')
        self.assertIn(b'addEventListener', resp.content)


class SeoAndDiscoveryTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('seo_user', password=STRONG)
        self.pub = ChatRoom.objects.create(name='public_arena', description='Camera publica SEO')
        self.priv = ChatRoom.objects.create(
            name='hidden_vault', is_private=True, owner=self.owner,
        )

    def test_robots_txt_renders_and_links_sitemap(self):
        resp = self.client.get('/robots.txt')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('text/plain', resp['Content-Type'])
        body = resp.content.decode()
        self.assertIn('Disallow: /admin/', body)
        self.assertIn('Disallow: /join/', body)
        self.assertIn('Sitemap: https://video.micutu.com/sitemap.xml', body)

    def test_sitemap_xml_lists_only_public_rooms(self):
        resp = self.client.get('/sitemap.xml')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('application/xml', resp['Content-Type'])
        body = resp.content.decode()
        self.assertIn('/room/public_arena/', body)
        self.assertNotIn('hidden_vault', body)

    def test_security_txt_renders(self):
        resp = self.client.get('/.well-known/security.txt')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Contact:', resp.content.decode())

    def test_seo_meta_tags_and_json_ld_on_index(self):
        resp = self.client.get('/')
        html = resp.content.decode()
        self.assertIn('property="og:title"', html)
        self.assertIn('name="twitter:card"', html)
        self.assertIn('rel="canonical"', html)
        self.assertIn('application/ld+json', html)

    def test_private_room_and_account_pages_have_noindex(self):
        self.client.force_login(self.owner)
        priv_html = self.client.get('/room/hidden_vault/').content.decode()
        self.assertIn('content="noindex, nofollow"', priv_html)
        pub_html = self.client.get('/room/public_arena/').content.decode()
        self.assertIn('content="noindex, nofollow"', pub_html)
        pw_html = self.client.get('/account/password/').content.decode()
        self.assertIn('content="noindex, nofollow"', pw_html)

    def test_public_preview_is_crawlable_and_excludes_history(self):
        Message.objects.create(room=self.pub, user=self.owner, content='private transcript marker')
        response = self.client.get('/room/public_arena/')
        self.assertContains(response, 'Camera publica SEO')
        self.assertContains(response, 'content="index, follow"')
        self.assertNotContains(response, 'private transcript marker')
        self.assertNotContains(response, 'chat-log')
        self.assertContains(response, 'https://video.micutu.com/room/public_arena/')
        self.assertEqual(self.client.get('/room/hidden_vault/').status_code, 302)

    def test_sitemap_excludes_authentication_and_private_content(self):
        sitemap = self.client.get('/sitemap.xml').content.decode()
        self.assertIn('/help/', sitemap)
        self.assertIn('/privacy/', sitemap)
        self.assertNotIn('/login/', sitemap)
        self.assertNotIn('/register/', sitemap)
        self.assertNotIn('hidden_vault', sitemap)

    def test_filtered_directory_and_authenticated_content_have_noindex(self):
        self.assertEqual(self.client.get('/?q=arena')['X-Robots-Tag'], 'noindex, nofollow')
        self.client.force_login(self.owner)
        private = self.client.get('/room/hidden_vault/')
        self.assertNotContains(private, 'rel="canonical"')
        self.assertEqual(private['X-Robots-Tag'], 'noindex, nofollow')


class ProfileDmAndExportViewTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user('alice', password=STRONG)
        self.bob = User.objects.create_user('bob', password=STRONG)
        self.room = ChatRoom.objects.create(name='general', owner=self.alice)
        Message.objects.create(room=self.room, user=self.alice, content='Salut din test!')

    def test_profile_update_and_json_endpoint(self):
        self.client.force_login(self.alice)
        resp = self.client.post('/account/profile/', {
            'bio': 'Full-stack dev',
            'status_emoji': '🚀',
            'status_text': 'Coding',
            'avatar_color': '#10b981',
        })
        self.assertRedirects(resp, '/account/profile/')
        data = self.client.get('/users/alice/profile/').json()
        self.assertEqual(data['bio'], 'Full-stack dev')
        self.assertEqual(data['status_emoji'], '🚀')
        self.assertEqual(data['avatar_color'], '#10b981')
        self.assertEqual(data['message_count'], 1)

    def test_start_dm_creates_private_room_between_two_users(self):
        self.client.force_login(self.alice)
        # Cannot DM yourself.
        self.assertEqual(self.client.post('/dm/alice/').status_code, 400)
        resp = self.client.post('/dm/bob/').json()
        self.assertTrue(resp['success'])
        dm_room = ChatRoom.objects.get(name=resp['room_name'])
        self.assertTrue(dm_room.is_private)
        self.assertTrue(dm_room.can_access(self.alice))
        self.assertTrue(dm_room.can_access(self.bob))

    def test_room_and_account_exports(self):
        self.client.force_login(self.alice)
        txt_resp = self.client.get('/room/general/export/?format=txt')
        self.assertEqual(txt_resp.status_code, 200)
        self.assertIn('Salut din test!', txt_resp.content.decode())

        json_resp = self.client.get('/room/general/export/?format=json')
        self.assertEqual(json_resp.status_code, 200)
        self.assertEqual(json.loads(json_resp.content)['room'], 'general')

        acc_resp = self.client.get('/account/export/')
        self.assertEqual(acc_resp.status_code, 200)
        self.assertEqual(json.loads(acc_resp.content)['username'], 'alice')


class IceServersViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('caller', password=STRONG)

    def test_requires_login(self):
        self.assertEqual(self.client.get('/ice-servers/').status_code, 302)

    def test_stun_only_by_default(self):
        self.client.force_login(self.user)
        data = self.client.get('/ice-servers/').json()
        self.assertTrue(data['iceServers'])
        self.assertFalse(any('username' in s for s in data['iceServers']))

    @override_settings(
        TURN_URLS=['turn:turn.example.com:3478'],
        TURN_SHARED_SECRET='top-secret',
        TURN_CREDENTIAL_TTL=3600,
    )
    def test_turn_credentials_are_valid_hmac(self):
        self.client.force_login(self.user)
        data = self.client.get('/ice-servers/').json()
        turn = next(s for s in data['iceServers'] if 'username' in s)
        expiry, _, username = turn['username'].partition(':')
        self.assertEqual(username, f'video-{self.user.pk}')
        expected = base64.b64encode(
            hmac.new(b'top-secret', turn['username'].encode(), hashlib.sha1).digest()
        ).decode()
        self.assertEqual(turn['credential'], expected)

    @override_settings(
        TURN_URLS=['turn:turn.example.com:3478'], TURN_SHARED_SECRET='top-secret',
    )
    def test_turn_credential_issuance_is_rate_limited_per_account(self):
        self.client.force_login(self.user)
        for _ in range(20):
            self.assertEqual(self.client.get('/ice-servers/').status_code, 200)
        self.assertEqual(self.client.get('/ice-servers/').status_code, 429)

    @override_settings(
        TURN_URLS=['turn:turn.example.com:3478'],
        TURN_SHARED_SECRET='top-secret',
        WEBRTC_FORCE_RELAY=True,
    )
    def test_force_relay_advertised_with_turn(self):
        self.client.force_login(self.user)
        data = self.client.get('/ice-servers/').json()
        self.assertEqual(data.get('iceTransportPolicy'), 'relay')

    @override_settings(WEBRTC_FORCE_RELAY=True)
    def test_force_relay_fails_closed_without_turn(self):
        self.client.force_login(self.user)
        response = self.client.get('/ice-servers/')
        self.assertEqual(response.status_code, 503)

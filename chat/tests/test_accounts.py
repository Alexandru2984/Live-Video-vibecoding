import time
from unittest.mock import patch

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from chat import two_factor
from chat.models import DeviceSession, RecoveryCode, TwoFactor
from chat.security import DEVICE_COOKIE

User = get_user_model()
PASSWORD = 'Synthetic-pass!748'


class AccountCase(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('ana', password=PASSWORD)

    def enable_factor(self, user=None):
        user = user or self.user
        secret = two_factor.read_secret(two_factor.start_enrolment(user))
        # Confirm with an older step so that the current one remains usable.
        past = time.time() - 30
        self.assertTrue(two_factor.verify_totp(user, pyotp.TOTP(secret).at(past), confirm=True))
        return pyotp.TOTP(secret)

    def sign_in(self, client=None, password=PASSWORD, **extra):
        return (client or self.client).post(
            '/login/', {'username': 'ana', 'password': password}, **extra)


class UsernameTests(AccountCase):
    def register(self, username):
        self.client.logout()
        self.client.post('/register/', {
            'username': username, 'password1': PASSWORD, 'password2': PASSWORD})
        return User.objects.filter(username=username).exists()

    @override_settings(REGISTRATION_RATE_LIMIT=50)
    def test_new_accounts_cannot_imitate_others(self):
        for name in ('ANA', 'аnа', 'admin', 'Micutu', 'a', 'ana maria', '-ana', 'ana.'):
            with self.subTest(name=name):
                self.assertFalse(self.register(name))
        self.assertTrue(self.register('ana.maria-2'))

    def test_existing_unusual_names_can_still_sign_in(self):
        User.objects.create_user('Ștefan@acasă', password=PASSWORD)
        self.client.post('/login/', {'username': 'Ștefan@acasă', 'password': PASSWORD})
        self.assertIn('_auth_user_id', self.client.session)

    def test_registration_does_not_disclose_known_email_addresses(self):
        User.objects.create_user('known', email='known@example.test')
        response = self.client.post('/register/', {
            'username': 'someone', 'email': 'known@example.test',
            'password1': PASSWORD, 'password2': PASSWORD})
        self.assertEqual(response.status_code, 302)


class TwoFactorTests(AccountCase):
    def test_password_alone_does_not_authenticate(self):
        totp = self.enable_factor()
        self.assertRedirects(self.sign_in(), '/login/verify/')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.client.get('/account/profile/').status_code, 302)
        self.assertRedirects(self.client.post('/login/verify/', {'code': totp.now()}), '/')
        self.assertIn('_auth_user_id', self.client.session)
        self.assertNotIn('pending_login', self.client.session)

    def test_code_cannot_be_replayed(self):
        totp = self.enable_factor()
        code = totp.now()
        self.assertTrue(two_factor.verify_totp(self.user, code))
        self.assertFalse(two_factor.verify_totp(self.user, code))

    def test_guessing_is_limited_and_correct_code_is_then_refused(self):
        totp = self.enable_factor()
        self.sign_in()
        with override_settings(LOGIN_RATE_LIMIT=3):
            for _ in range(3):
                self.client.post('/login/verify/', {'code': '000000'})
            response = self.client.post('/login/verify/', {'code': totp.now()})
        self.assertContains(response, 'Prea multe încercări')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_pending_step_expires_and_ends_with_a_password_change(self):
        totp = self.enable_factor()
        self.sign_in()
        with patch('chat.account_views.time.time', return_value=time.time() + 301):
            self.assertRedirects(self.client.post('/login/verify/', {'code': totp.now()}), '/login/')
        self.sign_in()
        self.user.set_password('Another-pass!748')
        self.user.save()
        self.assertRedirects(self.client.post('/login/verify/', {'code': totp.now()}), '/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_recovery_code_works_once(self):
        self.enable_factor()
        code = two_factor.generate_recovery_codes(self.user)[0]
        self.sign_in()
        self.client.post('/login/verify/', {'code': code.lower().replace('-', ' ')})
        self.assertIn('_auth_user_id', self.client.session)
        self.assertFalse(two_factor.use_recovery_code(self.user, code))
        self.assertEqual(two_factor.remaining_recovery_codes(self.user), 9)

    def test_secret_and_codes_are_not_stored_in_plain_text(self):
        totp = self.enable_factor()
        codes = two_factor.generate_recovery_codes(self.user)
        self.assertNotIn(totp.secret, TwoFactor.objects.get().encrypted_secret)
        stored = set(RecoveryCode.objects.values_list('code_hash', flat=True))
        self.assertFalse(stored & {c.replace('-', '') for c in codes} | (stored & set(codes)))

    def test_enrolment_through_the_page_signs_out_other_devices(self):
        other = Client()
        self.sign_in(other)
        other.get('/')
        self.sign_in()
        page = self.client.get('/account/security/?setup')
        self.assertContains(page, 'data:image/svg+xml')
        self.assertEqual(page.context['setup_secret'],
                         self.client.get('/account/security/?setup').context['setup_secret'])
        code = pyotp.TOTP(page.context['setup_secret']).now()
        done = self.client.post('/account/security/', {
            'action': 'enable', 'code': code, 'password': PASSWORD})
        self.assertEqual(len(done.context['codes']), 10)
        self.assertEqual(other.get('/account/profile/').status_code, 302)
        self.assertEqual(self.client.get('/account/profile/').status_code, 200)

    def test_enabling_requires_the_password(self):
        self.client.force_login(self.user)
        secret = self.client.get('/account/security/?setup').context['setup_secret']
        for data in ({}, {'password': 'wrong'}):
            page = self.client.post('/account/security/?setup', {
                'action': 'enable', 'code': pyotp.TOTP(secret).now()} | data)
            self.assertContains(page, 'Parolă incorectă.')
            self.assertIsNone(page.context['codes'])
        self.assertFalse(two_factor.is_enabled(self.user))
        self.assertEqual(two_factor.remaining_recovery_codes(self.user), 0)

    def test_disabling_requires_the_password(self):
        self.enable_factor()
        self.client.force_login(self.user)
        self.client.post('/account/security/', {'action': 'disable', 'password': 'wrong'})
        self.assertTrue(two_factor.is_enabled(self.user))
        self.client.post('/account/security/', {'action': 'disable', 'password': PASSWORD})
        self.assertFalse(two_factor.is_enabled(self.user))


class RecoveryTests(AccountCase):
    def recover(self, code, **data):
        return self.client.post('/login/recover/', {
            'username': 'ana', 'code': code,
            'new_password1': 'Brand-new-pass!91', 'new_password2': 'Brand-new-pass!91'} | data)

    def test_recovery_code_sets_a_new_password_and_ends_sessions(self):
        other = Client()
        self.sign_in(other)
        other.get('/')
        code = two_factor.generate_recovery_codes(self.user)[0]
        self.assertRedirects(self.recover(code), '/login/')
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('Brand-new-pass!91'))
        self.assertEqual(other.get('/account/profile/').status_code, 302)
        self.assertContains(self.recover(code), 'nu se potrivesc')

    def test_weak_password_does_not_consume_the_code(self):
        code = two_factor.generate_recovery_codes(self.user)[0]
        self.recover(code, new_password1='123', new_password2='123')
        self.assertTrue(two_factor.has_recovery_code(self.user, code))

    def test_unknown_user_and_wrong_code_look_the_same(self):
        wrong = self.recover('AAAAA-AAAAA').context['error']
        self.assertEqual(self.recover('AAAAA-AAAAA', username='nobody').context['error'], wrong)

    def test_attempts_share_the_login_budget(self):
        code = two_factor.generate_recovery_codes(self.user)[0]
        with override_settings(LOGIN_RATE_LIMIT=2):
            self.recover('AAAAA-AAAAA')
            self.recover('AAAAA-AAAAA')
            self.assertContains(self.recover(code), 'Prea multe încercări')


class DeviceTests(AccountCase):
    def test_strangers_cannot_lock_a_known_browser_out(self):
        self.sign_in()
        self.client.post('/logout/')
        self.assertIn(DEVICE_COOKIE, self.client.cookies)
        attacker = Client(REMOTE_ADDR='198.51.100.7')
        with override_settings(LOGIN_RATE_LIMIT=2):
            for _ in range(5):
                self.sign_in(attacker, password='wrong')
            self.assertContains(self.sign_in(attacker), 'Prea multe încercări')
            self.sign_in()
        self.assertIn('_auth_user_id', self.client.session)

    def test_forged_device_cookie_gets_no_extra_budget(self):
        attacker = Client()
        with override_settings(LOGIN_RATE_LIMIT=2):
            for attempt in range(3):
                attacker.cookies[DEVICE_COOKIE] = f'forged-{attempt}'
                self.sign_in(attacker, password='wrong', REMOTE_ADDR=f'198.51.100.{attempt + 1}')
            self.assertContains(self.sign_in(attacker), 'Prea multe încercări')

    def test_sessions_are_listed_and_can_be_ended(self):
        other = Client(HTTP_USER_AGENT='Mozilla/5.0 (iPhone) AppleWebKit Version/19 Safari/604')
        self.sign_in(other)
        other.get('/')
        self.sign_in()
        page = self.client.get('/account/security/')
        self.assertContains(page, 'Safari pe iPhone')
        self.assertEqual(DeviceSession.objects.count(), 2)
        self.client.post('/account/security/', {'action': 'end_others'})
        self.assertEqual(Session.objects.filter(device__user=self.user).count(), 1)
        self.assertEqual(other.get('/account/profile/').status_code, 302)

    def test_password_change_ends_other_sessions_but_keeps_this_one(self):
        other = Client()
        self.sign_in(other)
        self.sign_in()
        self.client.post('/account/password/', {
            'old_password': PASSWORD, 'new_password1': 'Brand-new-pass!91',
            'new_password2': 'Brand-new-pass!91'})
        self.assertEqual(self.client.get('/account/security/').status_code, 200)
        self.assertEqual(other.get('/account/profile/').status_code, 302)
        self.assertEqual(DeviceSession.objects.count(), 1)

    def test_production_cookies_are_bound_to_this_host(self):
        self.sign_in()
        for name in (settings.SESSION_COOKIE_NAME, DEVICE_COOKIE):
            cookie = self.client.cookies[name]
            self.assertTrue(name.startswith('__Host-'))
            self.assertTrue(cookie['secure'] and cookie['httponly'])
            self.assertEqual((cookie['path'], cookie['domain']), ('/', ''))


class AdminAccessTests(AccountCase):
    def test_admin_requires_staff_and_a_second_factor(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get('/admin/', follow=True).status_code, 403)
        User.objects.filter(pk=self.user.pk).update(is_staff=True, is_superuser=True)
        self.assertRedirects(self.client.get('/admin/login/'), '/account/security/')
        self.assertEqual(self.client.get('/admin/').status_code, 302)
        self.enable_factor()
        self.assertEqual(self.client.get('/admin/').status_code, 200)

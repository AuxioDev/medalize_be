import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase
from rest_framework import status
from rest_framework.test import APITestCase

from apps.users.models import SocialAccount, UserDevice
from apps.users.social import SocialTokenError

User = get_user_model()

SOCIAL_URL = '/api/auth/social/{provider}/'
SOCIAL_COMPLETE_URL = '/api/auth/social/complete/'
PHONE_VERIFY_CONFIRM_URL = '/api/auth/phone/verify/confirm/'
DEVICES_URL = '/api/auth/devices/'
REVOKE_ALL_URL = '/api/auth/devices/revoke-all/'
LOGIN_URL = '/api/auth/login/'
REFRESH_URL = '/api/auth/token/refresh/'
REGISTER_URL = '/api/auth/register/'

PATIENT_PHONE = '+994501234567'
OTHER_PHONE = '+994551234567'


def _extract_code(sms_body):
    return re.search(r'\b(\d{6})\b', sms_body).group(1)


def google_claims(**kwargs):
    claims = {
        'provider_uid': 'google-uid-123',
        'email': 'social@test.com',
        'email_verified': True,
        'first_name': 'Sol',
        'last_name': 'User',
    }
    claims.update(kwargs)
    return claims


class SocialAuthTestCase(APITestCase):
    def setUp(self):
        cache.clear()

    def social_login(self, provider='google', **payload):
        data = {'id_token': 'fake-token', 'device_id': 'device-abc',
                'device_name': 'Pixel 9', 'platform': 'android'}
        data.update(payload)
        return self.client.post(SOCIAL_URL.format(provider=provider), data, format='json')


class SocialLoginTests(SocialAuthTestCase):
    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_new_social_login_returns_pending_token_not_tokens(self, mock_verify):
        # No matching SocialAccount — phone is the unique identifier now, so
        # a brand new social sign-up can't create a User row in one round
        # trip (see SocialCompleteView). No account/session is created here.
        res = self.social_login()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['code'], 'phone_required')
        self.assertIn('pending_social_token', res.data)
        self.assertNotIn('access', res.data)
        self.assertFalse(User.objects.exists())
        mock_verify.assert_called_once_with('google', 'fake-token')

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_social_complete_then_verify_creates_user_with_tokens(self, mock_verify):
        res = self.social_login()
        token = res.data['pending_social_token']

        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            complete_res = self.client.post(SOCIAL_COMPLETE_URL, {
                'pending_social_token': token, 'phone': PATIENT_PHONE,
            }, format='json')
        self.assertEqual(complete_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(complete_res.data['phone'], PATIENT_PHONE)
        self.assertNotIn('access', complete_res.data)

        user = User.objects.get(phone=PATIENT_PHONE)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.first_name, 'Sol')
        self.assertFalse(user.is_phone_verified)
        account = SocialAccount.objects.get(provider='google', provider_uid='google-uid-123')
        self.assertEqual(account.user, user)
        self.assertEqual(account.email, 'social@test.com')

        code = _extract_code(mock_send.call_args[0][1])
        cache.clear()
        verify_res = self.client.post(PHONE_VERIFY_CONFIRM_URL, {
            'phone': PATIENT_PHONE, 'code': code,
        }, format='json')
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        self.assertIn('access', verify_res.data)
        user.refresh_from_db()
        self.assertTrue(user.is_phone_verified)

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_expired_or_tampered_pending_token_is_rejected(self, mock_verify):
        res = self.client.post(SOCIAL_COMPLETE_URL, {
            'pending_social_token': 'not-a-real-token', 'phone': PATIENT_PHONE,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'invalid_token')

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_repeat_login_after_completion_reuses_same_user(self, mock_verify):
        res = self.social_login()
        token = res.data['pending_social_token']
        with patch('apps.users.views.send_transactional_sms.delay'):
            self.client.post(SOCIAL_COMPLETE_URL, {
                'pending_social_token': token, 'phone': PATIENT_PHONE,
            }, format='json')
        user_id = str(User.objects.get(phone=PATIENT_PHONE).id)
        User.objects.filter(pk=user_id).update(is_phone_verified=True)

        cache.clear()
        res2 = self.social_login()
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.data['user_id'], user_id)
        self.assertEqual(User.objects.filter(phone=PATIENT_PHONE).count(), 1)
        self.assertEqual(SocialAccount.objects.count(), 1)

    def _complete(self, phone):
        cache.clear()
        token = self.social_login().data['pending_social_token']
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            res = self.client.post(SOCIAL_COMPLETE_URL, {
                'pending_social_token': token, 'phone': phone,
            }, format='json')
        return res, mock_send, token

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_no_session_until_the_phone_is_verified(self, mock_verify):
        self._complete(PATIENT_PHONE)
        res = self.social_login()
        self.assertNotIn('access', res.data)
        self.assertEqual(res.data['code'], 'phone_required')

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_unfinished_signup_can_be_resumed_with_a_corrected_phone(self, mock_verify):
        _, first_send, _ = self._complete(OTHER_PHONE)
        old_code = _extract_code(first_send.call_args[0][1])
        res, mock_send, token = self._complete(PATIENT_PHONE)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.get().phone, PATIENT_PHONE)

        cache.clear()
        code = _extract_code(mock_send.call_args[0][1])
        if old_code != code:
            stale = self.client.post(
                PHONE_VERIFY_CONFIRM_URL, {'phone': PATIENT_PHONE, 'code': old_code}, format='json')
            self.assertEqual(stale.status_code, status.HTTP_400_BAD_REQUEST)
        ok = self.client.post(
            PHONE_VERIFY_CONFIRM_URL, {'phone': PATIENT_PHONE, 'code': code}, format='json')
        self.assertIn('access', ok.data)

        # The pending token must not move a finished account to another number.
        replay = self.client.post(SOCIAL_COMPLETE_URL, {
            'pending_social_token': token, 'phone': OTHER_PHONE,
        }, format='json')
        self.assertEqual(replay.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(User.objects.get().phone, PATIENT_PHONE)

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_password_reset_drops_a_strangers_link_on_an_unverified_number(self, mock_verify):
        self._complete(PATIENT_PHONE)
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            self.client.post('/api/auth/password/reset/', {'phone': PATIENT_PHONE}, format='json')
        res = self.client.post('/api/auth/password/reset/confirm/', {
            'phone': PATIENT_PHONE, 'code': _extract_code(mock_send.call_args[0][1]),
            'new_password': 'Fresh1234',
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertFalse(SocialAccount.objects.exists())

    @patch('apps.users.views.verify_id_token', return_value=google_claims(email=''))
    def test_missing_email_from_provider_still_allows_phone_signup(self, mock_verify):
        # Email is never required to create a phone+OTP account — a provider
        # that shares no email still falls straight to the phone_required step.
        res = self.social_login()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['code'], 'phone_required')

    @patch('apps.users.views.verify_id_token',
           side_effect=SocialTokenError('Invalid or expired Google token.', 'social.google_invalid_token'))
    def test_invalid_token_returns_401(self, mock_verify):
        res = self.social_login()
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'social_token_invalid')

    def test_unknown_provider_returns_404(self):
        res = self.social_login(provider='facebook')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_inactive_account_cannot_social_login(self, mock_verify):
        # Needs an already-linked SocialAccount to reach the is_active
        # check at all — a brand new social sign-up (no matching
        # SocialAccount) always dead-ends into phone_required first.
        user = User.objects.create_user(
            phone=PATIENT_PHONE, password=None, role='patient',
            first_name='Old', last_name='Name', is_active=False,
        )
        SocialAccount.objects.create(
            user=user, provider='google', provider_uid='google-uid-123', email='social@test.com',
        )
        res = self.social_login()
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'invalid_credentials')

    @patch('apps.users.views.verify_id_token', return_value=google_claims())
    def test_social_login_creates_user_device_on_verify_confirm(self, mock_verify):
        # Device registration happens where a session is actually issued —
        # phone/verify/confirm/, not social/complete/ (which, like
        # RegisterView, returns 201 with no tokens). See _upsert_device.
        res = self.social_login()
        token = res.data['pending_social_token']
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            self.client.post(SOCIAL_COMPLETE_URL, {
                'pending_social_token': token, 'phone': PATIENT_PHONE,
            }, format='json')
        code = _extract_code(mock_send.call_args[0][1])

        cache.clear()
        verify_res = self.client.post(PHONE_VERIFY_CONFIRM_URL, {
            'phone': PATIENT_PHONE, 'code': code,
            'device_id': 'device-abc', 'device_name': 'Pixel 9', 'platform': 'android',
        }, format='json')
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        device = UserDevice.objects.get(device_id='device-abc')
        self.assertEqual(device.user.phone, PATIENT_PHONE)
        self.assertEqual(device.platform, 'android')
        self.assertTrue(device.jti)


class UserDeviceTests(SocialAuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, {
            'phone': PATIENT_PHONE, 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'patient', 'first_name': 'Jane', 'last_name': 'Doe', 'privacy_consent': True,
        }, format='json')
        # Not what this test class is exercising — see PhoneVerificationTests
        # in test_auth.py for the gate itself.
        User.objects.filter(phone=PATIENT_PHONE).update(is_phone_verified=True)
        cache.clear()

    def _login(self, device_id='device-1', device_name='iPhone 16', platform='ios'):
        cache.clear()
        res = self.client.post(LOGIN_URL, {
            'phone': PATIENT_PHONE, 'password': 'Pass1234',
            'device_id': device_id, 'device_name': device_name, 'platform': platform,
        }, format='json')
        cache.clear()
        return res

    def test_login_with_device_id_creates_device(self):
        res = self._login()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        device = UserDevice.objects.get(device_id='device-1')
        self.assertEqual(device.device_name, 'iPhone 16')
        self.assertEqual(device.platform, 'ios')

    def test_new_device_login_sends_no_alert(self):
        # No new-device alert channel exists at all since User.email was
        # removed (Task #18) — see _upsert_device.
        with patch('apps.notifications.tasks.send_transactional_email.delay') as mock_send:
            res = self._login()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        mock_send.assert_not_called()

    def test_second_login_same_device_updates_without_duplicate(self):
        self._login()
        res = self._login()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(UserDevice.objects.filter(device_id='device-1').count(), 1)

    def test_logout_removes_only_that_session_from_the_list(self):
        first = self._login(device_id='device-1').data
        self._login(device_id='device-2')
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {first['access']}")
        res = self.client.post('/api/auth/logout/', {'refresh': first['refresh']}, format='json')
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            list(UserDevice.objects.values_list('device_id', flat=True)), ['device-2'],
        )

    def test_login_without_device_id_creates_no_device(self):
        cache.clear()
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(UserDevice.objects.exists())

    def test_device_list_marks_current_device(self):
        self._login(device_id='device-1')
        session2 = self._login(device_id='device-2', device_name='Pixel 9', platform='android')

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {session2.data["access"]}')
        res = self.client.get(DEVICES_URL, HTTP_X_DEVICE_ID='device-2')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data), 2)
        by_id = {d['device_id']: d for d in res.data}
        self.assertTrue(by_id['device-2']['is_current'])
        self.assertFalse(by_id['device-1']['is_current'])

    def test_revoke_device_blacklists_its_refresh_token(self):
        session1 = self._login(device_id='device-1')
        session2 = self._login(device_id='device-2')
        device1 = UserDevice.objects.get(device_id='device-1')

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {session2.data["access"]}')
        res = self.client.delete(f'{DEVICES_URL}{device1.pk}/')
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(UserDevice.objects.filter(pk=device1.pk).exists())

        # The revoked device can no longer refresh; the surviving one still can.
        self.client.credentials()
        cache.clear()
        res1 = self.client.post(REFRESH_URL, {'refresh': session1.data['refresh']}, format='json')
        self.assertEqual(res1.status_code, status.HTTP_401_UNAUTHORIZED)
        res2 = self.client.post(REFRESH_URL, {'refresh': session2.data['refresh']}, format='json')
        self.assertEqual(res2.status_code, status.HTTP_200_OK)

    def test_cannot_revoke_another_users_device(self):
        self._login(device_id='device-1')
        device = UserDevice.objects.get(device_id='device-1')
        self.client.post(REGISTER_URL, {
            'phone': OTHER_PHONE, 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'patient', 'first_name': 'Other', 'last_name': 'User', 'privacy_consent': True,
        }, format='json')
        User.objects.filter(phone=OTHER_PHONE).update(is_phone_verified=True)
        cache.clear()
        other = self.client.post(LOGIN_URL, {'phone': OTHER_PHONE, 'password': 'Pass1234'}, format='json')
        cache.clear()

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {other.data["access"]}')
        res = self.client.delete(f'{DEVICES_URL}{device.pk}/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(UserDevice.objects.filter(pk=device.pk).exists())

    def test_revoke_all_blacklists_other_sessions_but_keeps_current(self):
        session1 = self._login(device_id='device-1')
        session2 = self._login(device_id='device-2')

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {session2.data["access"]}')
        res = self.client.post(REVOKE_ALL_URL, HTTP_X_DEVICE_ID='device-2')
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.client.credentials()
        cache.clear()
        res1 = self.client.post(REFRESH_URL, {'refresh': session1.data['refresh']}, format='json')
        self.assertEqual(res1.status_code, status.HTTP_401_UNAUTHORIZED)
        res2 = self.client.post(REFRESH_URL, {'refresh': session2.data['refresh']}, format='json')
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        # Only the current device record survives.
        self.assertEqual(list(UserDevice.objects.values_list('device_id', flat=True)), ['device-2'])

    def test_revoke_all_without_device_id_revokes_everything(self):
        session1 = self._login(device_id='device-1')
        session2 = self._login(device_id='device-2')

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {session2.data["access"]}')
        res = self.client.post(REVOKE_ALL_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.client.credentials()
        cache.clear()
        for session in (session1, session2):
            r = self.client.post(REFRESH_URL, {'refresh': session.data['refresh']}, format='json')
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(UserDevice.objects.exists())

    def test_token_refresh_updates_device_jti_and_last_seen(self):
        session = self._login(device_id='device-1')
        device = UserDevice.objects.get(device_id='device-1')
        old_jti = device.jti

        cache.clear()
        res = self.client.post(REFRESH_URL, {
            'refresh': session.data['refresh'], 'device_id': 'device-1',
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        device.refresh_from_db()
        self.assertNotEqual(device.jti, old_jti)

    def test_devices_require_authentication(self):
        res = self.client.get(DEVICES_URL)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        res = self.client.post(REVOKE_ALL_URL)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)


class SecretHardeningTests(SimpleTestCase):
    def test_short_secret_key_raises_improperly_configured(self):
        from config.settings import _validate_secret

        with self.assertRaises(ImproperlyConfigured):
            _validate_secret('SECRET_KEY', 'too-short')

    def test_long_secret_key_passes(self):
        from config.settings import _validate_secret

        _validate_secret('SECRET_KEY', 'x' * 50)  # must not raise

    def test_identical_jwt_and_django_secrets_raise_improperly_configured(self):
        from config.settings import _validate_secrets_distinct

        secret = 'y' * 60
        with self.assertRaises(ImproperlyConfigured):
            _validate_secrets_distinct(secret, secret)

    def test_distinct_secrets_pass(self):
        from config.settings import _validate_secrets_distinct

        _validate_secrets_distinct('a' * 60, 'b' * 60)  # must not raise

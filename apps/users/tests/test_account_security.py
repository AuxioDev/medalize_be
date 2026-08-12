import re
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.users.models import PhoneChangeRequest

User = get_user_model()

REGISTER_URL = '/api/auth/register/'
LOGIN_URL = '/api/auth/login/'
REFRESH_URL = '/api/auth/token/refresh/'
DEACTIVATE_URL = '/api/auth/deactivate/'
PHONE_CHANGE_URL = '/api/auth/phone/change/'
PHONE_CHANGE_CONFIRM_URL = '/api/auth/phone/change/confirm/'

PATIENT_PHONE = '+994501234567'
NEW_PHONE = '+994551234567'
OTHER_PHONE = '+994701234567'


def _extract_code(sms_body):
    return re.search(r'\b(\d{6})\b', sms_body).group(1)


class AccountSecurityTestCase(APITestCase):
    """Base class that registers a patient and clears throttle cache."""

    def setUp(self):
        cache.clear()
        self.client.post(REGISTER_URL, {
            'phone': PATIENT_PHONE, 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'patient', 'first_name': 'Jane', 'last_name': 'Doe', 'privacy_consent': True,
        }, format='json')
        # Not what this test class is exercising — see PhoneVerificationTests
        # in test_auth.py for the gate itself.
        User.objects.filter(phone=PATIENT_PHONE).update(is_phone_verified=True)
        cache.clear()
        self.user = User.objects.get(phone=PATIENT_PHONE)

    def _login(self, phone=PATIENT_PHONE, password='Pass1234'):
        cache.clear()
        res = self.client.post(LOGIN_URL, {'phone': phone, 'password': password}, format='json')
        cache.clear()
        return res

    def _authenticate(self, access):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')


class AccountDeactivateTests(AccountSecurityTestCase):
    def test_deactivate_wrong_password_returns_400_and_stays_active(self):
        session = self._login().data
        self._authenticate(session['access'])
        res = self.client.post(DEACTIVATE_URL, {'password': 'WrongPass1'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_deactivate_missing_password_returns_400(self):
        session = self._login().data
        self._authenticate(session['access'])
        res = self.client.post(DEACTIVATE_URL, {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deactivate_without_auth_returns_401(self):
        res = self.client.post(DEACTIVATE_URL, {'password': 'Pass1234'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_deactivate_sets_inactive_and_revokes_all_sessions(self):
        session1 = self._login().data
        session2 = self._login().data

        self._authenticate(session1['access'])
        res = self.client.post(DEACTIVATE_URL, {'password': 'Pass1234'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

        # Every refresh token — including the calling session's — is blacklisted.
        cache.clear()
        self.client.credentials()
        for session in (session1, session2):
            refresh_res = self.client.post(REFRESH_URL, {'refresh': session['refresh']}, format='json')
            self.assertEqual(refresh_res.status_code, status.HTTP_401_UNAUTHORIZED)

        # Login is rejected while the account is deactivated.
        login_res = self._login()
        self.assertEqual(login_res.status_code, status.HTTP_401_UNAUTHORIZED)


class PhoneChangeRequestTests(AccountSecurityTestCase):
    def setUp(self):
        super().setUp()
        session = self._login().data
        self._authenticate(session['access'])

    def test_request_sends_code_to_new_phone(self):
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            res = self.client.post(PHONE_CHANGE_URL, {
                'new_phone': NEW_PHONE, 'password': 'Pass1234',
            }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(PhoneChangeRequest.objects.filter(user=self.user, used=False).count(), 1)
        mock_send.assert_called_once()
        sent_phone, sent_body = mock_send.call_args[0]
        self.assertEqual(sent_phone, NEW_PHONE)
        self.assertRegex(sent_body, r'\d{6}')

    def test_request_wrong_password_returns_400(self):
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            res = self.client.post(PHONE_CHANGE_URL, {
                'new_phone': NEW_PHONE, 'password': 'WrongPass1',
            }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PhoneChangeRequest.objects.count(), 0)
        mock_send.assert_not_called()

    def test_request_phone_taken_by_other_user_returns_400(self):
        User.objects.create_user(
            phone=NEW_PHONE, password='Pass1234', role='patient',
            first_name='O', last_name='U',
        )
        res = self.client.post(PHONE_CHANGE_URL, {
            'new_phone': NEW_PHONE, 'password': 'Pass1234',
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(PhoneChangeRequest.objects.count(), 0)

    def test_request_cooldown_skips_second_code(self):
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send1:
            res1 = self.client.post(PHONE_CHANGE_URL, {
                'new_phone': NEW_PHONE, 'password': 'Pass1234',
            }, format='json')
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        cache.clear()
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send2:
            res2 = self.client.post(PHONE_CHANGE_URL, {
                'new_phone': NEW_PHONE, 'password': 'Pass1234',
            }, format='json')
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(PhoneChangeRequest.objects.count(), 1)
        mock_send1.assert_called_once()
        mock_send2.assert_not_called()

    def test_new_request_after_cooldown_invalidates_previous_code(self):
        with patch('apps.users.views.send_transactional_sms.delay'):
            self.client.post(PHONE_CHANGE_URL, {
                'new_phone': '+994551111111', 'password': 'Pass1234',
            }, format='json')
        first = PhoneChangeRequest.objects.get()
        # Age the first code past the 60 s cooldown window.
        PhoneChangeRequest.objects.filter(pk=first.pk).update(
            expires_at=timezone.now() + timedelta(minutes=8),
        )
        cache.clear()
        with patch('apps.users.views.send_transactional_sms.delay'):
            self.client.post(PHONE_CHANGE_URL, {
                'new_phone': NEW_PHONE, 'password': 'Pass1234',
            }, format='json')
        first.refresh_from_db()
        self.assertTrue(first.used)
        self.assertEqual(PhoneChangeRequest.objects.filter(used=False).count(), 1)
        self.assertEqual(PhoneChangeRequest.objects.filter(used=False).get().new_phone, NEW_PHONE)


class PhoneChangeConfirmTests(AccountSecurityTestCase):
    def setUp(self):
        super().setUp()
        self.session1 = self._login().data
        self.session2 = self._login().data
        self._authenticate(self.session1['access'])

    def _request_code(self, new_phone=NEW_PHONE):
        cache.clear()
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            res = self.client.post(PHONE_CHANGE_URL, {
                'new_phone': new_phone, 'password': 'Pass1234',
            }, format='json')
        cache.clear()
        assert res.status_code == status.HTTP_200_OK, res.data
        return _extract_code(mock_send.call_args[0][1])

    def _make_request(self, code='123456', **overrides):
        fields = {
            'user': self.user,
            'new_phone': NEW_PHONE,
            'code_hash': make_password(code),
            'expires_at': timezone.now() + timedelta(minutes=10),
        }
        fields.update(overrides)
        return PhoneChangeRequest.objects.create(**fields)

    def test_full_cycle_changes_phone_revokes_sessions_and_notifies_old_number(self):
        code = self._request_code()
        with patch('apps.users.views.send_transactional_sms.delay') as mock_alert:
            res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': code}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['phone'], NEW_PHONE)

        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, NEW_PHONE)
        self.assertTrue(PhoneChangeRequest.objects.get().used)

        # Notification about the change went to the old number.
        mock_alert.assert_called_once()
        alerted_phone, alert_body = mock_alert.call_args[0]
        self.assertEqual(alerted_phone, PATIENT_PHONE)
        self.assertIn(NEW_PHONE, alert_body)

        # All sessions are revoked — both refresh tokens are blacklisted.
        cache.clear()
        self.client.credentials()
        for session in (self.session1, self.session2):
            refresh_res = self.client.post(REFRESH_URL, {'refresh': session['refresh']}, format='json')
            self.assertEqual(refresh_res.status_code, status.HTTP_401_UNAUTHORIZED)

        # The old number no longer logs in; the new one does.
        old_login = self._login(phone=PATIENT_PHONE)
        self.assertEqual(old_login.status_code, status.HTTP_401_UNAUTHORIZED)
        new_login = self._login(phone=NEW_PHONE)
        self.assertEqual(new_login.status_code, status.HTTP_200_OK)

    def test_confirm_wrong_code_returns_400_and_counts_attempt(self):
        request = self._make_request(code='123456')
        res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '654321'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        request.refresh_from_db()
        self.assertEqual(request.attempts, 1)
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, PATIENT_PHONE)

    def test_confirm_expired_code_returns_400(self):
        self._make_request(code='123456', expires_at=timezone.now() - timedelta(minutes=1))
        res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '123456'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, PATIENT_PHONE)

    def test_confirm_without_pending_request_returns_400(self):
        res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '123456'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_code_retired_after_max_attempts(self):
        request = self._make_request(code='123456')
        for _ in range(PhoneChangeRequest.MAX_ATTEMPTS):
            cache.clear()
            res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '000000'}, format='json')
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        request.refresh_from_db()
        self.assertTrue(request.used)

        # Even the correct code is now rejected — the code is spent.
        cache.clear()
        res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '123456'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, PATIENT_PHONE)

    def test_confirm_phone_taken_meanwhile_returns_400_and_burns_code(self):
        request = self._make_request(code='123456')
        User.objects.create_user(
            phone=NEW_PHONE, password='Pass1234', role='patient',
            first_name='O', last_name='U',
        )
        res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '123456'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        request.refresh_from_db()
        self.assertTrue(request.used)
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, PATIENT_PHONE)

    def test_confirm_code_scoped_to_requesting_user(self):
        other = User.objects.create_user(
            phone=OTHER_PHONE, password='Pass1234', role='patient',
            first_name='O', last_name='U',
        )
        PhoneChangeRequest.objects.create(
            user=other, new_phone='+994701111111',
            code_hash=make_password('123456'),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        # Authenticated as self.user — another user's code must not match.
        res = self.client.post(PHONE_CHANGE_CONFIRM_URL, {'code': '123456'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

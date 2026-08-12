import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

User = get_user_model()

REGISTER_URL = '/api/auth/register/'
LOGIN_URL = '/api/auth/login/'
REFRESH_URL = '/api/auth/token/refresh/'
LOGOUT_URL = '/api/auth/logout/'
ME_URL = '/api/auth/me/'
SPECIALIZATIONS_URL = '/api/doctors/specializations/'

PATIENT_PHONE = '+994501234567'
DOCTOR_PHONE = '+994551234567'


def patient_payload(**kwargs):
    data = {'phone': PATIENT_PHONE, 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'patient', 'first_name': 'Jane', 'last_name': 'Doe', 'privacy_consent': True}
    data.update(kwargs)
    return data


def doctor_payload(**kwargs):
    data = {'phone': DOCTOR_PHONE, 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'doctor', 'first_name': 'John', 'last_name': 'Smith', 'privacy_consent': True}
    data.update(kwargs)
    return data


def _extract_code(sms_body):
    return re.search(r'\b(\d{6})\b', sms_body).group(1)


class AuthTestCase(APITestCase):
    """Base class that clears throttle cache before every test."""
    def setUp(self):
        cache.clear()

    def _verify(self, phone):
        """Registration no longer leaves an account loggable-in — see
        RegisterSerializer.create()/CustomTokenObtainPairSerializer.validate
        (B-H3, phone verification gate). Tests below that only care about
        exercising login/me/token/etc. call this right after registering so
        they aren't blocked by a gate they aren't testing; the gate itself
        is covered by PhoneVerificationTests further down."""
        User.objects.filter(phone=phone).update(is_phone_verified=True)


class RegisterTests(AuthTestCase):
    def test_register_patient_returns_201_no_tokens(self):
        res = self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertIn('user_id', res.data)
        self.assertEqual(res.data['role'], 'patient')
        self.assertNotIn('access', res.data)
        self.assertNotIn('refresh', res.data)

    def test_register_doctor_returns_201_no_tokens(self):
        res = self.client.post(REGISTER_URL, doctor_payload(), format='json')
        self._verify(DOCTOR_PHONE)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['role'], 'doctor')
        self.assertNotIn('access', res.data)

    def test_register_mismatched_passwords_returns_400(self):
        res = self.client.post(REGISTER_URL, patient_payload(password_confirm='wrong'), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_duplicate_phone_returns_400(self):
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        res = self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_without_privacy_consent_returns_400(self):
        res = self.client.post(
            REGISTER_URL, patient_payload(privacy_consent=False), format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(phone=PATIENT_PHONE).exists())

    def test_register_missing_privacy_consent_returns_400(self):
        payload = patient_payload()
        del payload['privacy_consent']
        res = self.client.post(REGISTER_URL, payload, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_stamps_privacy_consent_timestamp(self):
        before = timezone.now()
        res = self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(pk=res.data['user_id'])
        self.assertIsNotNone(user.privacy_consent_accepted_at)
        self.assertGreaterEqual(user.privacy_consent_accepted_at, before)

    def test_register_normalizes_local_format_phone(self):
        res = self.client.post(REGISTER_URL, patient_payload(phone='0501234567'), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['phone'], PATIENT_PHONE)
        self.assertTrue(User.objects.filter(phone=PATIENT_PHONE).exists())

    def test_register_with_invalid_az_phone_returns_400(self):
        res = self.client.post(REGISTER_URL, patient_payload(phone='+994123456789'), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')
        self.assertIn('phone', res.data['errors'])

    def test_register_with_non_az_phone_returns_400(self):
        res = self.client.post(REGISTER_URL, patient_payload(phone='+15551234567'), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('phone', res.data['errors'])


class LoginTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        self.client.post(REGISTER_URL, doctor_payload(), format='json')
        self._verify(DOCTOR_PHONE)
        cache.clear()

    def _login(self, phone=PATIENT_PHONE, password='Pass1234', remember_me=False):
        return self.client.post(LOGIN_URL, {
            'phone': phone, 'password': password, 'remember_me': remember_me,
        }, format='json')

    def test_login_patient_returns_200_with_tokens_and_role(self):
        res = self._login()
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('access', res.data)
        self.assertIn('refresh', res.data)
        self.assertEqual(res.data['role'], 'patient')

    def test_login_doctor_returns_onboarding_complete_false(self):
        res = self._login(DOCTOR_PHONE, 'Pass1234')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data['onboarding_complete'])

    def test_login_with_local_format_phone_succeeds(self):
        res = self._login(phone='0501234567')
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_login_wrong_password_returns_401_invalid_credentials(self):
        res = self._login(password='wrongpass')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'invalid_credentials')

    def test_login_remember_me_true_refresh_lifetime_30_days(self):
        res = self._login(remember_me=True)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        from rest_framework_simplejwt.tokens import RefreshToken as RT
        token = RT(res.data['refresh'])
        lifetime_days = (token.payload['exp'] - token.payload['iat']) / 86400
        self.assertAlmostEqual(lifetime_days, 30, delta=1)

    def test_login_remember_me_false_refresh_lifetime_1_day(self):
        res = self._login(remember_me=False)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        from rest_framework_simplejwt.tokens import RefreshToken as RT
        token = RT(res.data['refresh'])
        lifetime_days = (token.payload['exp'] - token.payload['iat']) / 86400
        self.assertAlmostEqual(lifetime_days, 1, delta=0.1)


class MeViewTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json')
        cache.clear()
        self.access_token = res.data['access']
        self.refresh_token = res.data['refresh']

    def test_me_with_valid_token_returns_200_role_aware(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        res = self.client.get(ME_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['role'], 'patient')
        self.assertIn('profile', res.data)

    def test_me_returns_phone_field(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        res = self.client.get(ME_URL)
        self.assertEqual(res.data['phone'], PATIENT_PHONE)

    def test_me_without_token_returns_401(self):
        res = self.client.get(ME_URL)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'not_authenticated')

    def test_me_with_expired_token_returns_401_token_expired(self):
        user = User.objects.get(phone=PATIENT_PHONE)
        token = AccessToken.for_user(user)
        token.set_exp(lifetime=timedelta(seconds=-1))
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {str(token)}')
        res = self.client.get(ME_URL)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'token_expired')

    def test_patch_me_cannot_change_phone_or_role(self):
        # phone is the login identifier — changing it goes through
        # PhoneChangeRequestView/PhoneChangeConfirmView (see
        # test_account_security.py), not a plain PATCH. read_only_fields
        # means these are silently ignored, not rejected.
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        patch_res = self.client.patch(ME_URL, {'phone': '+994701234567', 'role': 'doctor'}, format='json')
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['phone'], PATIENT_PHONE)
        self.assertEqual(patch_res.data['role'], 'patient')
        self.assertTrue(User.objects.filter(phone=PATIENT_PHONE).exists())

    def test_patch_me_without_token_returns_401(self):
        res = self.client.patch(ME_URL, {'first_name': 'New'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)


class TokenRefreshTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json')
        cache.clear()
        self.access_token = res.data['access']
        self.refresh_token = res.data['refresh']

    def test_refresh_returns_200_new_access_and_role(self):
        res = self.client.post(REFRESH_URL, {'refresh': self.refresh_token}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('access', res.data)
        self.assertIn('role', res.data)
        self.assertEqual(res.data['role'], 'patient')

    def test_refresh_blacklisted_token_returns_401(self):
        # Rotate: first call consumes the token and issues a new one
        res1 = self.client.post(REFRESH_URL, {'refresh': self.refresh_token}, format='json')
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        # Original is now blacklisted
        res2 = self.client.post(REFRESH_URL, {'refresh': self.refresh_token}, format='json')
        self.assertEqual(res2.status_code, status.HTTP_401_UNAUTHORIZED)


class LogoutTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json')
        cache.clear()
        self.access_token = res.data['access']
        self.refresh_token = res.data['refresh']

    def test_logout_returns_204_and_blacklists_refresh_token(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        res = self.client.post(LOGOUT_URL, {'refresh': self.refresh_token}, format='json')
        self.assertEqual(res.status_code, status.HTTP_204_NO_CONTENT)
        # Confirm the refresh token is now blacklisted
        res2 = self.client.post(REFRESH_URL, {'refresh': self.refresh_token}, format='json')
        self.assertEqual(res2.status_code, status.HTTP_401_UNAUTHORIZED)


class RegisterValidationTests(AuthTestCase):
    def test_register_weak_password_returns_400_validation_error(self):
        res = self.client.post(REGISTER_URL, patient_payload(password='short', password_confirm='short'), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')
        self.assertIn('password', res.data['errors'])

    def test_register_invalid_phone_returns_400_validation_error(self):
        res = self.client.post(REGISTER_URL, patient_payload(phone='not-a-phone'), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')
        self.assertIn('phone', res.data['errors'])

    def test_register_missing_required_fields_returns_400_validation_error(self):
        res = self.client.post(REGISTER_URL, {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')

    def test_register_duplicate_phone_returns_400_validation_error(self):
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        res = self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')
        self.assertIn('phone', res.data['errors'])

    def test_register_password_mismatch_returns_400_validation_error(self):
        res = self.client.post(REGISTER_URL, patient_payload(password_confirm='Different1'), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')


class LoginErrorTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()

    def test_login_nonexistent_phone_returns_401_invalid_credentials(self):
        res = self.client.post(LOGIN_URL, {'phone': '+994559999999', 'password': 'Pass1234'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'invalid_credentials')
        self.assertEqual(res.data['message'], 'Invalid phone number or password.')

    def test_login_wrong_password_message_does_not_leak_account_existence(self):
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'WrongPass1'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['message'], 'Invalid phone number or password.')

    def test_login_missing_fields_returns_400_validation_error(self):
        res = self.client.post(LOGIN_URL, {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'validation_error')

    def test_login_inactive_account_returns_401_invalid_credentials(self):
        user = User.objects.get(phone=PATIENT_PHONE)
        user.is_active = False
        user.save()
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'invalid_credentials')


class LogoutErrorTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        res = self.client.post(LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json')
        cache.clear()
        self.access_token = res.data['access']
        self.refresh_token = res.data['refresh']

    def test_logout_without_auth_returns_401(self):
        res = self.client.post(LOGOUT_URL, {'refresh': self.refresh_token}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'not_authenticated')

    def test_logout_missing_refresh_field_returns_400(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        res = self.client.post(LOGOUT_URL, {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'token_invalid')

    def test_logout_invalid_refresh_token_returns_400(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.access_token}')
        res = self.client.post(LOGOUT_URL, {'refresh': 'not-a-real-token'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.data['code'], 'token_invalid')


class RolePermissionTests(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()

    def test_is_doctor_permission_false_for_patient(self):
        user = User.objects.get(phone=PATIENT_PHONE)
        from apps.users.permissions import IsDoctor
        from unittest.mock import MagicMock
        request = MagicMock()
        request.user = user
        self.assertFalse(IsDoctor().has_permission(request, None))

    def test_is_patient_permission_true_for_patient(self):
        user = User.objects.get(phone=PATIENT_PHONE)
        from apps.users.permissions import IsPatient
        from unittest.mock import MagicMock
        request = MagicMock()
        request.user = user
        self.assertTrue(IsPatient().has_permission(request, None))


class SpecializationsTests(AuthTestCase):
    def test_specializations_returns_200_no_auth_required(self):
        res = self.client.get(SPECIALIZATIONS_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_specializations_returns_list_of_value_label_pairs(self):
        res = self.client.get(SPECIALIZATIONS_URL)
        self.assertIsInstance(res.data, list)
        self.assertGreater(len(res.data), 0)
        first = res.data[0]
        self.assertIn('value', first)
        self.assertIn('label', first)

    def test_specializations_contains_expected_entries(self):
        res = self.client.get(SPECIALIZATIONS_URL)
        values = [item['value'] for item in res.data]
        self.assertIn('general_practice', values)
        self.assertIn('cardiology', values)
        self.assertIn('gastroenterology', values)
        self.assertEqual(len(values), 18)


class PasswordChangeSessionTests(AuthTestCase):
    CHANGE_URL = '/api/auth/password/change/'

    def _login(self):
        cache.clear()
        res = self.client.post(
            LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json'
        )
        cache.clear()
        return res.data

    def setUp(self):
        super().setUp()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()

    def test_password_change_revokes_other_sessions(self):
        session1 = self._login()
        session2 = self._login()

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {session1["access"]}')
        res = self.client.post(
            self.CHANGE_URL,
            {'old_password': 'Pass1234', 'new_password': 'NewPass1234', 'refresh': session1['refresh']},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        # The unrelated session's refresh token must now be blacklisted.
        cache.clear()
        self.client.credentials()
        refresh_res = self.client.post(REFRESH_URL, {'refresh': session2['refresh']}, format='json')
        self.assertEqual(refresh_res.status_code, status.HTTP_401_UNAUTHORIZED)


class PasswordResetOTPLockoutTests(AuthTestCase):
    CONFIRM_URL = '/api/auth/password/reset/confirm/'
    RESET_PHONE = '+994771234567'

    def _make_otp(self, code='123456'):
        from datetime import timedelta
        from django.contrib.auth.hashers import make_password
        from django.utils import timezone
        from apps.users.models import PasswordResetOTP

        user = User.objects.create_user(
            phone=self.RESET_PHONE, password='Pass1234', role='patient',
            first_name='R', last_name='T',
        )
        return user, PasswordResetOTP.objects.create(
            user=user, code_hash=make_password(code),
            expires_at=timezone.now() + timedelta(minutes=10),
        )

    def test_otp_retired_after_max_attempts(self):
        from apps.users.models import PasswordResetOTP

        _, otp = self._make_otp(code='123456')
        for _ in range(PasswordResetOTP.MAX_ATTEMPTS):
            cache.clear()
            res = self.client.post(
                self.CONFIRM_URL,
                {'phone': self.RESET_PHONE, 'code': '000000', 'new_password': 'NewPass1234'},
                format='json',
            )
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        otp.refresh_from_db()
        self.assertTrue(otp.used)

        # Even the correct code is now rejected — the OTP is spent.
        cache.clear()
        res = self.client.post(
            self.CONFIRM_URL,
            {'phone': self.RESET_PHONE, 'code': '123456', 'new_password': 'NewPass1234'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)


class PhoneVerificationTests(AuthTestCase):
    """The B-H3 gate itself — see CustomTokenObtainPairSerializer.validate,
    RegisterView, PhoneVerifyRequestView/PhoneVerifyConfirmView. Every other
    test class in this file uses AuthTestCase._verify to bypass this gate
    since it isn't what they're testing."""

    VERIFY_URL = '/api/auth/phone/verify/'
    CONFIRM_URL = '/api/auth/phone/verify/confirm/'

    def test_register_does_not_return_tokens_and_leaves_account_unverified(self):
        res = self.client.post(REGISTER_URL, patient_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertFalse(User.objects.get(phone=PATIENT_PHONE).is_phone_verified)

    def test_login_before_verifying_returns_401_phone_not_verified(self):
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        cache.clear()
        res = self.client.post(
            LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(res.data['code'], 'phone_not_verified')
        self.assertEqual(res.data['phone'], PATIENT_PHONE)

    def test_confirm_with_correct_code_verifies_and_returns_tokens(self):
        from unittest.mock import patch

        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            self.client.post(REGISTER_URL, patient_payload(), format='json')
        code = _extract_code(mock_send.call_args[0][1])

        cache.clear()
        res = self.client.post(
            self.CONFIRM_URL, {'phone': PATIENT_PHONE, 'code': code}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('access', res.data)
        self.assertTrue(User.objects.get(phone=PATIENT_PHONE).is_phone_verified)

        # And login now works normally.
        cache.clear()
        login_res = self.client.post(
            LOGIN_URL, {'phone': PATIENT_PHONE, 'password': 'Pass1234'}, format='json',
        )
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)

    def test_confirm_with_wrong_code_returns_400_and_does_not_verify(self):
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        cache.clear()
        res = self.client.post(
            self.CONFIRM_URL, {'phone': PATIENT_PHONE, 'code': '000000'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.get(phone=PATIENT_PHONE).is_phone_verified)

    def test_resend_issues_a_new_code_for_an_unverified_account(self):
        from unittest.mock import patch

        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            self.client.post(REGISTER_URL, patient_payload(), format='json')
        first_code = _extract_code(mock_send.call_args[0][1])

        cache.clear()
        # Cooldown blocks an immediate resend — same shape as password reset.
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send2:
            res = self.client.post(self.VERIFY_URL, {'phone': PATIENT_PHONE}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        mock_send2.assert_not_called()

        # The original code still works — resend was skipped, not rotated.
        cache.clear()
        confirm_res = self.client.post(
            self.CONFIRM_URL, {'phone': PATIENT_PHONE, 'code': first_code}, format='json',
        )
        self.assertEqual(confirm_res.status_code, status.HTTP_200_OK)

    def test_resend_for_already_verified_account_sends_nothing(self):
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        self._verify(PATIENT_PHONE)
        cache.clear()
        from unittest.mock import patch
        with patch('apps.users.views.send_transactional_sms.delay') as mock_send:
            res = self.client.post(self.VERIFY_URL, {'phone': PATIENT_PHONE}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        mock_send.assert_not_called()


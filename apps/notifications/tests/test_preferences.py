import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APITestCase

from apps.notifications.models import NotificationPreference
from apps.notifications.tasks import _category_for_push_type, _send_email, _send_push, _within_quiet_hours

User = get_user_model()

REGISTER_URL = '/api/auth/register/'
LOGIN_URL = '/api/auth/login/'
PREFERENCES_URL = '/api/notifications/preferences/'


def patient_payload(**kwargs):
    data = {'email': 'patient@test.com', 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'patient', 'first_name': 'Jane', 'last_name': 'Doe', 'privacy_consent': True}
    data.update(kwargs)
    return data


class NotificationAuthTestCase(APITestCase):
    """Registers and logs in a patient, leaving an authenticated client."""

    def setUp(self):
        cache.clear()
        self.client.post(REGISTER_URL, patient_payload(), format='json')
        User.objects.filter(email='patient@test.com').update(is_email_verified=True)
        cache.clear()
        res = self.client.post(
            LOGIN_URL, {'email': 'patient@test.com', 'password': 'Pass1234'}, format='json'
        )
        cache.clear()
        self.token = res.data['access']
        self.user = User.objects.get(email='patient@test.com')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.token}')


class NotificationPreferenceAPITests(NotificationAuthTestCase):
    def test_get_creates_default_row_enabled(self):
        res = self.client.get(PREFERENCES_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data['push_enabled'])
        self.assertTrue(res.data['email_enabled'])
        self.assertTrue(NotificationPreference.objects.filter(user=self.user).exists())

    def test_get_without_auth_returns_401(self):
        self.client.credentials()
        res = self.client.get(PREFERENCES_URL)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_patch_disables_push_only(self):
        res = self.client.patch(PREFERENCES_URL, {'push_enabled': False}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data['push_enabled'])
        self.assertTrue(res.data['email_enabled'])
        prefs = NotificationPreference.objects.get(user=self.user)
        self.assertFalse(prefs.push_enabled)
        self.assertTrue(prefs.email_enabled)

    def test_patch_persists_across_get(self):
        self.client.patch(PREFERENCES_URL, {'email_enabled': False}, format='json')
        res = self.client.get(PREFERENCES_URL)
        self.assertFalse(res.data['email_enabled'])

    def test_get_includes_category_and_quiet_hours_defaults(self):
        res = self.client.get(PREFERENCES_URL)
        self.assertTrue(res.data['care_push_enabled'])
        self.assertTrue(res.data['messages_push_enabled'])
        self.assertTrue(res.data['account_push_enabled'])
        self.assertFalse(res.data['quiet_hours_enabled'])
        self.assertEqual(res.data['quiet_hours_start'], '22:00:00')
        self.assertEqual(res.data['quiet_hours_end'], '08:00:00')

    def test_patch_disables_one_category_leaves_others_untouched(self):
        res = self.client.patch(PREFERENCES_URL, {'messages_push_enabled': False}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data['messages_push_enabled'])
        self.assertTrue(res.data['care_push_enabled'])
        self.assertTrue(res.data['account_push_enabled'])

    def test_patch_sets_quiet_hours(self):
        res = self.client.patch(PREFERENCES_URL, {
            'quiet_hours_enabled': True,
            'quiet_hours_start': '23:00:00',
            'quiet_hours_end': '07:30:00',
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        prefs = NotificationPreference.objects.get(user=self.user)
        self.assertTrue(prefs.quiet_hours_enabled)
        self.assertEqual(prefs.quiet_hours_start, datetime.time(23, 0))
        self.assertEqual(prefs.quiet_hours_end, datetime.time(7, 30))


class NotificationGatingTests(APITestCase):
    """Verifies the send helpers actually respect stored preferences."""

    def setUp(self):
        self.user = User.objects.create_user(
            email='gated@test.com', password='Pass1234', role='patient',
            first_name='G', last_name='T',
        )

    def test_send_email_skipped_when_disabled(self):
        NotificationPreference.objects.create(user=self.user, email_enabled=False)
        _send_email('Subject', 'Body', self.user)
        self.assertEqual(len(mail.outbox), 0)

    def test_send_email_sent_when_enabled(self):
        NotificationPreference.objects.create(user=self.user, email_enabled=True)
        _send_email('Subject', 'Body', self.user)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])

    def test_send_email_defaults_to_enabled_without_existing_row(self):
        # No NotificationPreference row yet — _send_email must create one via
        # get_or_create rather than crash, defaulting to enabled.
        _send_email('Subject', 'Body', self.user)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(NotificationPreference.objects.get(user=self.user).email_enabled)

    def test_send_push_skipped_when_disabled(self):
        # push_enabled=False must short-circuit before any Firebase call is
        # attempted, so this must not raise even without FIREBASE_CREDENTIALS_JSON.
        NotificationPreference.objects.create(user=self.user, push_enabled=False)
        _send_push(self.user, 'Title', 'Body')
        # No exception is the assertion here; nothing observable to check since
        # push has no local side effect in tests.

    def test_send_push_skipped_when_category_disabled(self):
        NotificationPreference.objects.create(user=self.user, messages_push_enabled=False)
        _send_push(self.user, 'Title', 'Body', data={'type': 'message', 'thread_id': 'x'})

    def test_send_push_skipped_during_quiet_hours(self):
        prefs = NotificationPreference.objects.create(
            user=self.user, quiet_hours_enabled=True,
            quiet_hours_start=datetime.time(0, 0), quiet_hours_end=datetime.time(23, 59, 59),
        )
        self.assertTrue(_within_quiet_hours(prefs))
        _send_push(self.user, 'Title', 'Body')


class PushCategoryMappingTests(APITestCase):
    def test_appointment_and_prescription_map_to_care(self):
        self.assertEqual(_category_for_push_type('appointment'), NotificationPreference.CATEGORY_CARE)
        self.assertEqual(_category_for_push_type('prescription'), NotificationPreference.CATEGORY_CARE)

    def test_message_maps_to_messages(self):
        self.assertEqual(_category_for_push_type('message'), NotificationPreference.CATEGORY_MESSAGES)

    def test_doctor_payment_subscription_hospital_map_to_account(self):
        for push_type in ('doctor', 'payment', 'subscription', 'hospital'):
            self.assertEqual(_category_for_push_type(push_type), NotificationPreference.CATEGORY_ACCOUNT)

    def test_unknown_or_missing_type_defaults_to_care(self):
        # Covers send_appointment_reminders, which calls deliver_email_and_push
        # with no `data` at all — must still gate as care, not crash.
        self.assertEqual(_category_for_push_type(None), NotificationPreference.CATEGORY_CARE)
        self.assertEqual(_category_for_push_type('something_new'), NotificationPreference.CATEGORY_CARE)


class QuietHoursWindowTests(APITestCase):
    def _prefs(self, start, end):
        user = User.objects.create_user(
            email=f'qh-{start}-{end}@test.com', password='Pass1234', role='patient',
            first_name='Q', last_name='H',
        )
        return NotificationPreference.objects.create(
            user=user, quiet_hours_start=start, quiet_hours_end=end,
        )

    def _at(self, hour, minute=0):
        return patch(
            'apps.notifications.tasks.timezone.localtime',
            return_value=datetime.datetime(2026, 1, 1, hour, minute),
        )

    def test_same_day_window_inside(self):
        prefs = self._prefs(datetime.time(9, 0), datetime.time(17, 0))
        with self._at(12, 0):
            self.assertTrue(_within_quiet_hours(prefs))

    def test_same_day_window_outside(self):
        prefs = self._prefs(datetime.time(9, 0), datetime.time(17, 0))
        with self._at(20, 0):
            self.assertFalse(_within_quiet_hours(prefs))

    def test_overnight_window_inside_after_midnight(self):
        prefs = self._prefs(datetime.time(22, 0), datetime.time(8, 0))
        with self._at(2, 0):
            self.assertTrue(_within_quiet_hours(prefs))

    def test_overnight_window_inside_before_midnight(self):
        prefs = self._prefs(datetime.time(22, 0), datetime.time(8, 0))
        with self._at(23, 0):
            self.assertTrue(_within_quiet_hours(prefs))

    def test_overnight_window_outside(self):
        prefs = self._prefs(datetime.time(22, 0), datetime.time(8, 0))
        with self._at(12, 0):
            self.assertFalse(_within_quiet_hours(prefs))

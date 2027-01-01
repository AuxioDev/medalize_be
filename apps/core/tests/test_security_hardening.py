"""Regression tests for the 2027-01-01 security pass."""
import os
import shutil
import tempfile
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.core.private_files import PrivateLocalStorage
from apps.family.models import Dependent
from apps.family.services import issue_consent_notice
from apps.payments.checks import check_mock_provider_not_live

User = get_user_model()
LOGIN_URL = '/api/auth/login/'
MOCK_URL = '/api/payments/mock-checkout/'
PHONE = '+994501234567'


class SecurityTestCase(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(
            phone=PHONE, password='Pass1234', role='patient', is_phone_verified=True,
        )


class ThrottleTests(SecurityTestCase):
    def _login(self, phone, forwarded):
        return self.client.post(
            LOGIN_URL, {'phone': phone, 'password': 'wrong'}, format='json',
            HTTP_X_FORWARDED_FOR=forwarded,
        ).status_code

    def test_spoofed_forwarded_header_does_not_reset_the_ip_limit(self):
        # nginx appends the real address last; everything before it is client input.
        codes = [
            self._login(f'+99450555{i:04d}', f'10.0.0.{i}, 203.0.113.9') for i in range(11)
        ]
        self.assertEqual(codes[:10], [401] * 10)
        self.assertEqual(codes[10], 429)

    def test_one_account_is_limited_across_many_addresses(self):
        codes = [
            self._login(PHONE if i % 2 else '0501234567', f'198.51.100.{i}') for i in range(31)
        ]
        self.assertEqual(codes[:30], [401] * 30)
        self.assertEqual(codes[30], 429)

    def test_malformed_login_bodies_are_rejected_cleanly(self):
        for body in ([], {'phone': {'a': 1}, 'password': 'x'}, {}):
            self.assertEqual(self.client.post(LOGIN_URL, body, format='json').status_code, 400)

    def test_current_password_cannot_be_guessed_with_a_stolen_token(self):
        self.client.force_authenticate(self.user)
        codes = [
            self.client.post('/api/auth/deactivate/', {'password': 'wrong'}, format='json').status_code
            for _ in range(21)
        ]
        self.assertEqual(codes[19], 400)
        self.assertEqual(codes[20], 429)


class MockCheckoutTests(SecurityTestCase):
    @override_settings(PAYMENT_PROVIDER='payriff')
    def test_page_does_not_exist_with_the_real_provider(self):
        self.assertEqual(self.client.get(MOCK_URL).status_code, 404)
        self.assertEqual(self.client.post(MOCK_URL, {'order_id': 'x'}).status_code, 404)

    @override_settings(PAYMENT_PROVIDER='mock', BACKEND_BASE_URL='https://api.docget.az')
    def test_only_own_urls_are_linked_or_redirected_to(self):
        page = self.client.get(MOCK_URL, {'cancel_url': 'javascript:alert(1)'})
        self.assertNotContains(page, 'javascript:')
        for url in ('https://api.docget.az.evil.com/', 'https://api.docget.az@evil.com/', '//evil.com'):
            res = self.client.post(MOCK_URL, {'approve_url': url})
            self.assertEqual(res.status_code, 204, url)
        ok = self.client.post(MOCK_URL, {'approve_url': 'https://api.docget.az/api/payments/return/'})
        self.assertEqual(ok.status_code, 302)

    def test_mock_provider_on_a_live_server_is_flagged(self):
        with override_settings(DEBUG=False, PAYMENT_PROVIDER='mock'):
            self.assertEqual([w.id for w in check_mock_provider_not_live(None)], ['payments.W001'])
        with override_settings(DEBUG=False, PAYMENT_PROVIDER='payriff'):
            self.assertEqual(check_mock_provider_not_live(None), [])


class PrivateFileTests(SecurityTestCase):
    def setUp(self):
        super().setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        override = override_settings(MEDIA_ROOT=root)
        override.enable()
        self.addCleanup(override.disable)
        storage = PrivateLocalStorage()
        self.url = storage.url(storage.save('records/lab.pdf', ContentFile(b'%PDF-1')))

    def test_signed_link_works_and_is_not_cacheable(self):
        res = self.client.get(self.url)
        self.assertEqual(b''.join(res.streaming_content), b'%PDF-1')
        self.assertEqual(res['Cache-Control'], 'private, no-store')
        self.assertNotIn('/media/', self.url)

    def test_forged_and_expired_links_are_refused(self):
        self.assertEqual(self.client.get('/api/files/records:lab.pdf/').status_code, 404)
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp() + 301):
            self.assertEqual(self.client.get(self.url).status_code, 404)


class ConsentSmsTests(SecurityTestCase):
    def _dependent(self, **kwargs):
        return Dependent.objects.create(
            managed_by=self.user, first_name='A', last_name='B', relationship='parent',
            date_of_birth=timezone.localdate() - timedelta(days=365 * 40),
            contact_phone='+994551234567', **kwargs,
        )

    @patch('apps.notifications.sms.send_transactional_sms.delay')
    def test_one_number_gets_at_most_three_notices_a_day(self, send):
        dependents = [self._dependent() for _ in range(5)]
        for dependent in dependents:
            issue_consent_notice(dependent)
        self.assertEqual(send.call_count, 3)
        dependents[-1].refresh_from_db()
        # Still due, so the daily sweep picks it up.
        self.assertIsNone(dependents[-1].consent_notice_sent_at)


class InputValidationTests(SecurityTestCase):
    def test_malformed_ids_and_coordinates_are_not_server_errors(self):
        self.client.force_authenticate(self.user)
        res = self.client.post('/api/favorites/', {'doctor_id': 'not-a-uuid'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'validation_error')
        for bad in ('nan', 'inf', '91'):
            res = self.client.get('/api/doctors/', {'lat': bad, 'lng': '49', 'ordering': 'distance'})
            self.assertEqual(res.status_code, 400, bad)
            with patch('apps.core.geocoding.requests.get') as outbound:
                res = self.client.get('/api/geocode/reverse/', {'lat': bad, 'lng': '49'})
            self.assertEqual(res.status_code, 400, bad)
            outbound.assert_not_called()


class SeedDataTests(SecurityTestCase):
    @override_settings(DEBUG=False)
    def test_refuses_default_passwords_on_a_live_server(self):
        with patch.dict('os.environ'):
            os.environ.pop('SEED_PASSWORD', None)
            with self.assertRaises(CommandError):
                call_command('seed_data', '--clear', stdout=StringIO())
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

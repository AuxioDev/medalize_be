from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from apps.notifications.sms import (
    ConsoleSmsProvider,
    HttpSmsProvider,
    OneSmsProvider,
    get_sms_provider,
)


class TestSettingsIsolationTests(SimpleTestCase):
    def test_suite_never_uses_a_real_gateway(self):
        # A developer's local .env holds live keys — config.test_settings must
        # blank them, or fixture phone numbers get real, paid SMS.
        self.assertIsInstance(get_sms_provider(), ConsoleSmsProvider)


@override_settings(SMS_API_URL='', SMS_API_KEY='')
class ProviderSelectionTests(SimpleTestCase):
    def test_console_provider_when_unconfigured(self):
        # Blank credentials always win, regardless of SMS_PROVIDER — this is
        # the dev/test/CI default (config.test_settings never sets these).
        self.assertIsInstance(get_sms_provider(), ConsoleSmsProvider)

    @override_settings(SMS_PROVIDER='onesms')
    def test_console_provider_when_unconfigured_even_with_onesms_selected(self):
        self.assertIsInstance(get_sms_provider(), ConsoleSmsProvider)


@override_settings(SMS_API_URL='https://gateway.example/send', SMS_API_KEY='test-key')
class ConfiguredProviderSelectionTests(SimpleTestCase):
    def test_generic_is_the_default(self):
        self.assertIsInstance(get_sms_provider(), HttpSmsProvider)

    @override_settings(SMS_PROVIDER='generic')
    def test_generic_explicit(self):
        self.assertIsInstance(get_sms_provider(), HttpSmsProvider)

    @override_settings(SMS_PROVIDER='onesms')
    def test_onesms_selected(self):
        self.assertIsInstance(get_sms_provider(), OneSmsProvider)


class HttpSmsProviderTests(SimpleTestCase):
    @patch('requests.post')
    def test_send_posts_expected_shape(self, mock_post):
        mock_post.return_value = Mock(status_code=200)
        provider = HttpSmsProvider('https://gateway.example/send', 'test-key', 'DocGet')

        provider.send('+994501234567', 'Your code is 123456')

        mock_post.assert_called_once_with(
            'https://gateway.example/send',
            json={'to': '+994501234567', 'text': 'Your code is 123456', 'from': 'DocGet'},
            headers={'Authorization': 'Bearer test-key'},
            timeout=10,
        )
        mock_post.return_value.raise_for_status.assert_called_once()


class OneSmsProviderTests(SimpleTestCase):
    @patch('requests.post')
    def test_send_posts_expected_shape(self, mock_post):
        mock_post.return_value = Mock(status_code=200)
        provider = OneSmsProvider('https://api.1sms.az/send', 'test-key', 'DocGet')

        provider.send('+994501234567', 'Your code is 123456')

        mock_post.assert_called_once_with(
            'https://api.1sms.az/send',
            json={'to': '+994501234567', 'text': 'Your code is 123456', 'senderName': 'DocGet'},
            headers={'X-API-Key': 'test-key'},
            timeout=10,
        )
        mock_post.return_value.raise_for_status.assert_called_once()

    @patch('requests.post')
    def test_send_raises_on_failure_response(self, mock_post):
        # send() must raise on failure — send_transactional_sms's try/except
        # is what logs it (see apps.notifications.sms module docstring).
        mock_post.return_value = Mock(status_code=401)
        mock_post.return_value.raise_for_status.side_effect = Exception('401 Unauthorized')
        provider = OneSmsProvider('https://api.1sms.az/send', 'bad-key', 'DocGet')

        with self.assertRaises(Exception):
            provider.send('+994501234567', 'Your code is 123456')

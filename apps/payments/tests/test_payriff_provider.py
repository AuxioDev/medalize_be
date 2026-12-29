"""PayriffProvider against the documented v3 request/response shapes, plus the
callback and the pending-payment re-check that feed on it."""
from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.payments.models import Payment
from apps.payments.providers.payriff import (
    PayriffConnectionError, PayriffError, PayriffProvider,
)
from apps.payments.tasks import recheck_pending_payments
from apps.payments.tests.test_payments import (
    STATUS_PATCH, WEBHOOK_URL, PaymentTestBase, payment_url,
)

HTTP_PATCH = 'apps.payments.providers.payriff.requests.request'


def reply(payload=None, code='00000', http=200):
    return Mock(
        ok=http < 400, status_code=http,
        json=Mock(return_value={'code': code, 'message': 'm', 'responseId': 'r', 'payload': payload}),
    )


class PayriffProviderTests(SimpleTestCase):
    def setUp(self):
        self.provider = PayriffProvider(secret_key='sk')

    def _create(self, **kwargs):
        return self.provider.create_order(**{
            'amount': '50.00', 'currency': 'AZN', 'description': 'd', 'lang': 'ru',
            'redirect_url': 'https://x/return', 'callback_url': 'https://x/hook', **kwargs,
        })

    def test_create_order(self):
        payload = {'orderId': 'o-1', 'sessionId': 's-1', 'paymentUrl': 'https://pay/o-1', 'transactionId': 7}
        with patch(HTTP_PATCH, return_value=reply(payload)) as http:
            order = self._create()
        self.assertEqual(http.call_args.args, ('POST', 'https://api.payriff.com/api/v3/orders'))
        self.assertEqual(http.call_args.kwargs['headers']['Authorization'], 'sk')
        self.assertEqual(http.call_args.kwargs['json'], {
            'amount': 50.0, 'currency': 'AZN', 'language': 'RU', 'description': 'd',
            'callbackUrl': 'https://x/hook', 'redirectUrl': 'https://x/return',
            'operation': 'PURCHASE', 'cardSave': False,
        })
        # orderId, not transactionId: status, refund and callback all use it.
        self.assertEqual((order.order_id, order.session_id, order.payment_url),
                         ('o-1', 's-1', 'https://pay/o-1'))

    def test_language_without_a_payriff_page_falls_back_to_english(self):
        payload = {'orderId': 'o', 'paymentUrl': 'https://pay/o'}
        with patch(HTTP_PATCH, return_value=reply(payload)) as http:
            self._create(lang='zh')
        self.assertEqual(http.call_args.kwargs['json']['language'], 'EN')

    def test_create_order_failures_raise(self):
        html = Mock(ok=False, status_code=502, json=Mock(side_effect=ValueError))
        for bad in (reply(code='14010', http=401), reply(code='15000'), reply({}), html):
            with self.subTest(bad=bad), patch(HTTP_PATCH, return_value=bad):
                with self.assertRaises(PayriffError):
                    self._create()

    def test_status_mapping(self):
        expected = {
            'APPROVED': 'paid', 'PAID': 'paid', 'DECLINED': 'failed', 'CANCELED': 'cancelled',
            'EXPIRED': 'cancelled', 'CREATED': 'pending', 'PENDING': 'pending',
            'REFUNDED': 'refunded', 'REVERSE': 'refunded',
        }
        for raw, ours in expected.items():
            with self.subTest(raw=raw), patch(HTTP_PATCH, return_value=reply({'paymentStatus': raw})) as http:
                self.assertEqual(self.provider.check_status('o-1'), ours)
                self.assertEqual(http.call_args.args, ('GET', 'https://api.payriff.com/api/v3/orders/o-1'))

    def test_statuses_that_are_not_a_plain_payment_are_never_read_as_paid(self):
        for raw in ('PREAUTH_APPROVED', 'PARTIAL', 'ACCEPTED', 'SOMETHING_NEW', None):
            with self.subTest(raw=raw), patch(HTTP_PATCH, return_value=reply({'paymentStatus': raw})):
                with self.assertRaises(PayriffError):
                    self.provider.check_status('o-1')

    def test_refund(self):
        with patch(HTTP_PATCH, return_value=reply()) as http:
            self.provider.refund_order('o-1', '50.00')
        self.assertEqual(http.call_args.args, ('POST', 'https://api.payriff.com/api/v3/refund'))
        body = http.call_args.kwargs['json']
        self.assertEqual((body['orderId'], body['amount']), ('o-1', 50.0))

    def test_rejected_refund_raises(self):
        with patch(HTTP_PATCH, return_value=reply(code='15400', http=400)):
            with self.assertRaises(PayriffError):
                self.provider.refund_order('o-1', '50.00')

    def test_refund_with_a_lost_response_is_settled_by_the_order_status(self):
        with patch(HTTP_PATCH, side_effect=[requests.Timeout(), reply({'paymentStatus': 'REFUNDED'})]):
            self.provider.refund_order('o-1', '50.00')
        with patch(HTTP_PATCH, side_effect=[requests.Timeout(), reply({'paymentStatus': 'APPROVED'})]):
            with self.assertRaises(PayriffConnectionError):
                self.provider.refund_order('o-1', '50.00')


@override_settings(BACKEND_BASE_URL='https://api.example')
class PayriffFlowTests(PaymentTestBase):
    """Only HTTP is faked, so the pieces are checked against each other."""

    def test_checkout_callback_paid(self):
        created = reply({'orderId': 'o-1', 'transactionId': 7, 'paymentUrl': 'https://pay/o-1'})
        with patch(HTTP_PATCH, return_value=created) as http:
            self.client.post(payment_url(self.appointment.id))
        sent = http.call_args.kwargs['json']
        self.assertTrue(sent['callbackUrl'].startswith(f'https://api.example{WEBHOOK_URL}'))
        self.assertTrue(sent['redirectUrl'].startswith('https://api.example/api/payments/return/'))

        self.client.credentials()
        with patch(HTTP_PATCH, return_value=reply({'orderId': 'o-1', 'paymentStatus': 'APPROVED'})):
            res = self.client.post(
                sent['callbackUrl'].removeprefix('https://api.example'),
                {'code': '00000', 'payload': {'orderId': 'o-1', 'paymentStatus': 'APPROVED'}},
                format='json',
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Payment.objects.get().status, Payment.STATUS_PAID)

    def test_browser_landing_on_the_callback_url_gets_the_return_page(self):
        self.client.credentials()
        res = self.client.get(f'{WEBHOOK_URL}?lang=ru')
        self.assertContains(res, 'medalize://payment-return')


class RecheckPendingPaymentsTests(PaymentTestBase):
    def _pending(self, age, **fields):
        payment = self._create_payment()
        Payment.objects.filter(pk=payment.pk).update(updated_at=timezone.now() - age, **fields)
        return payment

    def test_lost_callback_is_recovered(self):
        payment = self._pending(timedelta(minutes=10))
        with patch(STATUS_PATCH, return_value=Payment.STATUS_PAID):
            recheck_pending_payments()
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.STATUS_PAID)

    def test_still_pending_keeps_ageing(self):
        payment = self._pending(timedelta(hours=1))
        with patch(STATUS_PATCH, return_value=Payment.STATUS_PENDING):
            recheck_pending_payments()
        payment.refresh_from_db()
        self.assertLess(payment.updated_at, timezone.now() - timedelta(minutes=50))

    def test_fresh_abandoned_and_mock_payments_are_skipped(self):
        payment = self._create_payment()
        for fields in (
            {'updated_at': timezone.now()},
            {'updated_at': timezone.now() - timedelta(days=4)},
            {'updated_at': timezone.now() - timedelta(hours=1), 'provider': 'mock'},
        ):
            Payment.objects.filter(pk=payment.pk).update(**fields)
            with self.subTest(fields=fields), patch(STATUS_PATCH) as check:
                recheck_pending_payments()
                check.assert_not_called()

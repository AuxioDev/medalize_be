"""Payriff (payriff.com) adapter — Azerbaijani card-acquiring gateway, API v3.

Written against https://docs.payriff.com (create-order, order-information,
refund-reverse, enum-reference, result-codes) and Payriff's own Python SDK
(github.com/PayRiff/payriff-python), both read on 2026-12-29. Not yet run
against the sandbox: that needs a merchant secret key.
"""
import logging

import requests
from django.conf import settings

from apps.payments.models import Payment

from .base import PaymentProvider, ProviderOrder

logger = logging.getLogger(__name__)

_BASE_URL = 'https://api.payriff.com/api/v3/'
_REQUEST_TIMEOUT = 10
# Refunds go through the bank and are slower. Together with the follow-up
# lookup in refund_order this must stay under gunicorn's 30 s worker timeout.
_REFUND_TIMEOUT = 15

# Says only that Payriff accepted the call; whether money moved is
# payload.paymentStatus.
_CODE_SUCCESS = '00000'

_LANGUAGES = {'az': 'AZ', 'ru': 'RU', 'en': 'EN'}

# paymentStatus → ours. Anything missing here raises, which leaves the row as
# it is. 'PAID' is not in Payriff's enum but is what the order-information
# page's example and the refund page use for a captured payment.
_STATUS_MAP = {
    'APPROVED': Payment.STATUS_PAID,
    'PAID': Payment.STATUS_PAID,
    'DECLINED': Payment.STATUS_FAILED,
    'CANCELED': Payment.STATUS_CANCELLED,
    'EXPIRED': Payment.STATUS_CANCELLED,
    'REFUNDED': Payment.STATUS_REFUNDED,
    'REVERSE': Payment.STATUS_REFUNDED,
    'CREATED': Payment.STATUS_PENDING,
    'PENDING': Payment.STATUS_PENDING,
    'IN_REVIEW': Payment.STATUS_PENDING,
}


class PayriffError(Exception):
    """Any non-success or unparseable Payriff response. Callers must read it
    as "status unknown, don't touch the Payment row", never as paid/failed."""


class PayriffConnectionError(PayriffError):
    """No answer at all, so the request may or may not have been carried out."""


class PayriffProvider(PaymentProvider):
    name = 'payriff'

    def __init__(self, secret_key=None):
        self.secret_key = secret_key if secret_key is not None else settings.PAYRIFF_SECRET_KEY

    def _request(self, method, path, *, json=None, timeout=_REQUEST_TIMEOUT):
        """Returns the response's ``payload``."""
        try:
            response = requests.request(
                method, f'{_BASE_URL}{path}', json=json, timeout=timeout,
                # The bare secret key, no "Bearer" prefix.
                headers={'Authorization': self.secret_key, 'Accept': 'application/json'},
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise PayriffConnectionError(f'Payriff {method} {path} failed: {exc}') from exc

        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise PayriffError(f'Payriff {method} {path}: unreadable HTTP {response.status_code} response')
        if not response.ok or data.get('code') != _CODE_SUCCESS:
            raise PayriffError(
                f"Payriff {method} {path}: HTTP {response.status_code}, code {data.get('code')!r}, "
                f"message {data.get('message')!r}, responseId {data.get('responseId')!r}"
            )
        payload = data.get('payload')
        return payload if isinstance(payload, dict) else {}

    def create_order(self, *, amount, currency, description, redirect_url, callback_url, lang):
        payload = self._request('POST', 'orders', json={
            'amount': float(amount),
            'currency': currency,
            'language': _LANGUAGES.get(lang, 'EN'),
            'description': description,
            'callbackUrl': callback_url,
            'redirectUrl': redirect_url,
            'operation': 'PURCHASE',
            'cardSave': False,
        })
        if not payload.get('orderId') or not payload.get('paymentUrl'):
            raise PayriffError('Payriff order response has no orderId/paymentUrl')
        return ProviderOrder(
            order_id=str(payload['orderId']),
            payment_url=payload['paymentUrl'],
            session_id=str(payload.get('sessionId') or ''),
        )

    def check_status(self, provider_order_id):
        payload = self._request('GET', f'orders/{provider_order_id}')
        raw_status = payload.get('paymentStatus')
        try:
            return _STATUS_MAP[raw_status]
        except KeyError:
            raise PayriffError(
                f'Unhandled Payriff paymentStatus {raw_status!r} for order {provider_order_id}'
            ) from None

    def refund_order(self, provider_order_id, amount):
        try:
            self._request('POST', 'refund', timeout=_REFUND_TIMEOUT, json={
                'orderId': provider_order_id,
                'amount': float(amount),
                'refundReason': 'Appointment cancelled',
            })
        except PayriffConnectionError:
            # The refund may have gone through before the connection dropped.
            if self.check_status(provider_order_id) != Payment.STATUS_REFUNDED:
                raise
            logger.info('Payriff refund for order %s confirmed after a lost response', provider_order_id)

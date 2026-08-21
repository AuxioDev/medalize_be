"""SMS delivery for the phone+OTP auth flow (phone verification, password
reset, phone change codes). Mirrors the send_transactional_email/send_mail
split in .tasks: a thin provider interface + a Celery task, so swapping the
underlying gateway never touches call sites in apps/users/views.py — only
get_sms_provider() and/or settings.SMS_*.

This app always owns OTP generation/verification (see PhoneVerificationOTP
in apps.users) — every provider here just delivers an already-rendered
`body` string. A gateway whose own API generates the code itself (e.g. a
vendor's "OTP as a service" endpoint) does not fit this interface; only
their plain "send this text" endpoint does.
"""
import logging

from celery import shared_task
from django.conf import settings

logger = logging.getLogger(__name__)


class SmsProvider:
    """Base interface. Concrete providers implement `send`; raise on failure
    so send_transactional_sms's try/except can log it, matching how
    send_transactional_email treats send_mail failures."""

    def send(self, phone, body):
        raise NotImplementedError


class ConsoleSmsProvider(SmsProvider):
    """Default backend when no gateway is configured — local dev, CI, and
    config.test_settings (which never sets SMS_API_URL/SMS_API_KEY) all land
    here. Logs instead of sending, the same role Django's console/locmem
    email backends play for EMAIL_BACKEND."""

    def send(self, phone, body):
        logger.info('[console-sms] to=%s body=%s', phone, body)


class HttpSmsProvider(SmsProvider):
    """Generic JSON-over-HTTP gateway adapter. Most SMS aggregators serving
    Azerbaijan (direct-connect to Azercell/Bakcell/Nar) expose exactly this
    shape: POST {to, text, from} with a bearer API key. If the specific
    provider chosen doesn't fit this shape, give it its own SmsProvider
    subclass rather than growing this one with per-provider special cases —
    get_sms_provider() is the only place that needs to know which one is
    active."""

    def __init__(self, api_url, api_key, sender_id, timeout=10):
        self.api_url = api_url
        self.api_key = api_key
        self.sender_id = sender_id
        self.timeout = timeout

    def send(self, phone, body):
        import requests
        response = requests.post(
            self.api_url,
            json={'to': phone, 'text': body, 'from': self.sender_id},
            headers={'Authorization': f'Bearer {self.api_key}'},
            timeout=self.timeout,
        )
        if not response.ok:
            logger.error('SMS gateway %s error %s: %s', self.api_url, response.status_code, response.text[:500])
        response.raise_for_status()


class OneSmsProvider(SmsProvider):
    """1sms.az (JOINUP MMC, https://1sms.az) adapter — verified against the
    account's own "External API Sənədləri" PDF (2026-08-19), not a guess.

    POST {SMS_API_URL} (the /sms/otp endpoint — a plain "send this text"
    call scoped to the OTP/notification channel, no send-time restriction;
    it does NOT auto-generate the code, so this still fits the module
    docstring's "app always owns OTP generation" rule) with body
    {"to", "text", "senderName"} and an `X-API-Key` header (not a bearer
    token). senderName must be one of the account's pre-approved names
    (e.g. "OTP 1SMS") or the request 403s with invalid_sender.

    ⚠️ The account may still be in 1sms.az's TEST/SANDBOX mode, in which
    SMS can only be delivered to the account's own registered number —
    every other recipient 403s with test_mode_phone_mismatch. Ask 1sms.az
    support (info@joinup.az) to disable test mode before relying on this
    for real user signups.
    """

    def __init__(self, api_url, api_key, sender_name, timeout=10):
        self.api_url = api_url
        self.api_key = api_key
        self.sender_name = sender_name
        self.timeout = timeout

    def send(self, phone, body):
        import requests
        response = requests.post(
            self.api_url,
            json={'to': phone, 'text': body, 'senderName': self.sender_name},
            headers={'X-API-Key': self.api_key},
            timeout=self.timeout,
        )
        if not response.ok:
            logger.error('SMS gateway %s error %s: %s', self.api_url, response.status_code, response.text[:500])
        response.raise_for_status()


def get_sms_provider():
    if not (settings.SMS_API_URL and settings.SMS_API_KEY):
        return ConsoleSmsProvider()
    if getattr(settings, 'SMS_PROVIDER', 'generic') == 'onesms':
        return OneSmsProvider(settings.SMS_API_URL, settings.SMS_API_KEY, settings.SMS_SENDER_ID)
    return HttpSmsProvider(settings.SMS_API_URL, settings.SMS_API_KEY, settings.SMS_SENDER_ID)


@shared_task
def send_transactional_sms(phone, body):
    """SMS counterpart to apps.notifications.tasks.send_transactional_email —
    used for phone-verification, password-reset and phone-change OTP codes.
    Always sent regardless of NotificationPreference (these are security/
    account codes, not discretionary notifications — same reasoning as
    send_transactional_email)."""
    try:
        get_sms_provider().send(phone, body)
    except Exception:
        logger.exception('Failed to send transactional SMS to %s', phone)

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
        response.raise_for_status()


class OneSmsProvider(SmsProvider):
    """1sms.az (JOINUP MMC, https://1sms.az) adapter — see
    REQUIRED_KEYS_AND_COSTS.txt item 13 for the account/pricing side.

    ⚠️  UNVERIFIED — NEEDS CONFIRMATION FROM 1SMS.AZ SUPPORT BEFORE
    PRODUCTION. Their public docs (1sms.az/sms-api) only describe their own
    auto-OTP endpoint, which generates and stores the code on THEIR side —
    that doesn't fit this module (see the module docstring: this app always
    owns OTP generation). What's needed instead is their plain "send this
    text" endpoint. The field names below (`to`/`message`/`senderName`) are
    carried over from the published OTP-endpoint shape as a starting guess
    for the raw-send endpoint, not a confirmed one — get the actual
    endpoint path and field names from 1sms.az support (info@joinup.az)
    after registration and update this class (and SMS_API_URL) to match
    before enabling SMS_PROVIDER=onesms in production.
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
            json={'to': phone, 'message': body, 'senderName': self.sender_name},
            headers={'Authorization': f'Bearer {self.api_key}'},
            timeout=self.timeout,
        )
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

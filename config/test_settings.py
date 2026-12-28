import os

# Blank every external-service credential BEFORE config.settings reads .env.
# django-environ never overwrites a variable that already exists, so these win
# over a developer's real local keys. Without this, a local test run (Celery is
# eager below) sent real requests to the SMS gateway — paid messages to
# whichever real people own the fixture phone numbers.
for _name in (
    'SMS_API_URL', 'SMS_API_KEY',
    'PAYRIFF_MERCHANT_ID', 'PAYRIFF_SECRET_KEY',
    'FIREBASE_CREDENTIALS_JSON', 'SENTRY_DSN',
    'CLOUDINARY_CLOUD_NAME', 'CLOUDINARY_API_KEY', 'CLOUDINARY_API_SECRET',
    'CLOUDINARY_AUTH_TOKEN_KEY',
):
    os.environ[_name] = ''
os.environ['SMS_PROVIDER'] = 'generic'

from .settings import *  # noqa: E402, F401, F403

# The existing payment test suite exercises PayriffProvider directly (patching
# apps.payments.providers.payriff.PayriffProvider.create_order/check_status
# and toggling PAYRIFF_MERCHANT_ID/PAYRIFF_SECRET_KEY via @override_settings).
# Pin it explicitly here so a future change to settings.py's default can't
# silently route these tests through MockCardProvider instead, unmocked;
# tests that specifically want the mock provider's behavior override this
# explicitly with @override_settings(PAYMENT_PROVIDER='mock').
PAYMENT_PROVIDER = 'payriff'

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    }
}

EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'

# Run .delay()/.apply_async() calls synchronously, in-process, instead of
# handing them to a real Celery broker (none is running in tests — every
# .delay() call was previously failing silently with a swallowed
# ConnectionError, so tasks queued from view code never actually executed).
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

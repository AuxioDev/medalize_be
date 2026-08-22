"""API error-message registry + the request language resolver.

Errors live in ``errors.json`` next to this module: one entry per error key,
each with en/ru/az/tr/fr/zh variants — same plain-JSON-registry pattern as
apps.notifications.i18n (notification/email bodies) and apps.users.i18n
(specialization labels), and for the same reason: no system ``gettext``
package needed in the Docker image.
"""
import json
from pathlib import Path

from apps.core.i18n import SUPPORTED_LANGUAGES

_ERRORS_PATH = Path(__file__).parent / 'errors.json'
_ERRORS = json.loads(_ERRORS_PATH.read_text(encoding='utf-8'))
_DEFAULT_LANG = 'en'


def resolve_language(request):
    """The language an API response/error to ``request`` should be rendered
    in. Precedence: ``Accept-Language`` header (the live UI language — sent
    by the mobile app's Dio interceptor on every request, including
    anonymous ones like login/register) > the authenticated user's saved
    preference (``user.language`` — synced best-effort after login, so it
    can lag a just-changed in-app language setting) > a ``?lang=`` query
    param (kept for the handful of pre-existing anonymous read endpoints
    that used it before Accept-Language was wired up) > English.

    Defensive against a missing/anonymous request, matching
    apps.users.i18n.viewer_language's contract (this function replaces its
    body; that name is kept as a thin wrapper for existing call sites)."""
    if request is not None:
        # getattr, not request.META directly: viewer_language's pre-existing
        # test doubles (FakeRequest/FakeAnonymousRequest in
        # apps.users.tests.test_i18n) only implement `.user`/`.query_params`,
        # not the full Django/DRF request surface.
        meta = getattr(request, 'META', {})
        header_lang = (meta.get('HTTP_ACCEPT_LANGUAGE') or '').split(',')[0].strip().lower()[:2]
        if header_lang in SUPPORTED_LANGUAGES:
            return header_lang
        user_lang = getattr(getattr(request, 'user', None), 'language', '')
        if user_lang in SUPPORTED_LANGUAGES:
            return user_lang
        query_lang = request.query_params.get('lang', '') if hasattr(request, 'query_params') else ''
        if query_lang in SUPPORTED_LANGUAGES:
            return query_lang
    return _DEFAULT_LANG


def error_message(key, lang, **kwargs):
    """Look up an error message by key + language and interpolate the named
    placeholders. Falls back to English if the language variant or the key
    itself is missing — a translation gap must never crash the request that
    triggered it."""
    variants = _ERRORS.get(key)
    if not variants:
        return key
    text = variants.get(lang) or variants.get(_DEFAULT_LANG) or key
    return text.format(**kwargs) if kwargs else text


def err(key, context_or_request=None, **kwargs):
    """One-call convenience for raise sites: ``err('appointments.slot_taken',
    self.context)`` in a serializer, or ``err('hospitals.not_found',
    request)`` in a view — accepts a serializer ``context`` dict, a request
    directly, or nothing (defaults to English, e.g. from a service function
    with no request in scope)."""
    request = context_or_request.get('request') if isinstance(context_or_request, dict) else context_or_request
    return error_message(key, resolve_language(request), **kwargs)

import logging

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import status
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotAuthenticated,
    NotFound,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.views import exception_handler
from rest_framework_simplejwt.exceptions import InvalidToken

from apps.core.i18n.errors import err

logger = logging.getLogger(__name__)


def custom_exception_handler(exc, context):
    if isinstance(exc, DjangoValidationError):
        # Raised by the ORM for e.g. a malformed UUID in a filter. That is bad
        # client input, not a server error.
        exc = ValidationError(exc.messages)

    response = exception_handler(exc, context)
    request = context.get('request')

    if isinstance(exc, Throttled):
        retry_after = int(exc.wait) if exc.wait else 60
        return Response(
            {'code': 'rate_limit_exceeded', 'retry_after_seconds': retry_after},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    if isinstance(exc, InvalidToken):
        # simplejwt puts the specific error reason in exc.detail['messages']
        # e.g. [{'token_class': ..., 'message': 'Token is expired'}]
        combined = ''
        if hasattr(exc, 'detail') and isinstance(exc.detail, dict):
            combined = str(exc.detail).lower()
            for msg_item in exc.detail.get('messages', []):
                combined += str(msg_item.get('message', '')).lower()

        if 'expired' in combined:
            return Response(
                {'code': 'token_expired', 'message': err('common.token_expired', request)},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if 'blacklisted' in combined:
            return Response(
                {'code': 'token_blacklisted', 'message': err('common.token_blacklisted', request)},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return Response(
            {'code': 'token_invalid', 'message': err('common.token_invalid', request)},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    if isinstance(exc, AuthenticationFailed):
        if isinstance(exc.detail, dict) and 'code' in exc.detail:
            return Response(exc.detail, status=status.HTTP_401_UNAUTHORIZED)
        detail = str(exc.detail).lower()
        if 'no active account' in detail or 'invalid' in detail or 'incorrect' in detail:
            return Response(
                {'code': 'invalid_credentials', 'message': err('users.invalid_credentials', request)},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return Response(
            {'code': 'token_invalid', 'message': str(exc.detail)},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    if isinstance(exc, NotAuthenticated):
        return Response(
            {'code': 'not_authenticated', 'message': err('common.not_authenticated', request)},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    if isinstance(exc, PermissionDenied):
        if isinstance(exc.detail, dict) and 'code' in exc.detail:
            return Response(exc.detail, status=status.HTTP_403_FORBIDDEN)
        request = context.get('request')
        role = getattr(getattr(request, 'user', None), 'role', None)
        return Response(
            {'code': 'permission_denied', 'role': role},
            status=status.HTTP_403_FORBIDDEN,
        )

    if isinstance(exc, NotFound):
        return Response(
            {'code': 'not_found', 'message': str(exc.detail)},
            status=status.HTTP_404_NOT_FOUND,
        )

    if isinstance(exc, ValidationError):
        return Response(
            {'code': 'validation_error', 'errors': exc.detail},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if response is None:
        # DRF didn't recognise this exception — i.e. an unexpected server error.
        # Always log it with a traceback. In production, return a consistent JSON
        # envelope (clients can't parse Django's HTML 500 page); in DEBUG, return
        # None so Django still renders the full traceback for developers.
        logger.error('Unhandled exception in API request', exc_info=exc)
        if settings.DEBUG:
            return None
        return Response(
            {'code': 'server_error', 'message': err('common.server_error', request)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return response

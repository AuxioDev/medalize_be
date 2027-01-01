from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle, UserRateThrottle

from .phone import InvalidPhoneNumber, normalize_az_phone


class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'


class RegisterRateThrottle(AnonRateThrottle):
    scope = 'register'


class PasswordResetRateThrottle(AnonRateThrottle):
    scope = 'password_reset'


class PhoneVerifyRateThrottle(AnonRateThrottle):
    scope = 'phone_verify'


class SocialLoginRateThrottle(AnonRateThrottle):
    scope = 'social_login'


class PhoneChangeRateThrottle(UserRateThrottle):
    scope = 'phone_change'


class PasswordCheckRateThrottle(UserRateThrottle):
    """For endpoints that verify the current password, so a stolen access
    token can't be used to guess it."""
    scope = 'password_check'


class LoginPhoneRateThrottle(SimpleRateThrottle):
    """Per-account companion to LoginRateThrottle's per-IP limit."""
    scope = 'login_phone'

    def get_cache_key(self, request, view):
        phone = request.data.get('phone') if isinstance(request.data, dict) else None
        if not isinstance(phone, str):
            return None
        try:
            # Same normalization as login, or "050..." and "+99450..." would
            # count as two accounts.
            phone = normalize_az_phone(phone)
        except InvalidPhoneNumber:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': phone}

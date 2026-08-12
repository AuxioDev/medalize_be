from rest_framework.throttling import AnonRateThrottle, UserRateThrottle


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

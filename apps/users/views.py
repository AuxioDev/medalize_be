import logging
import secrets
from datetime import timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)
from PIL import Image

from apps.core.i18n.errors import err, resolve_language
from apps.core.uploads import randomize_upload_filename
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from .permissions import IsPatient
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.notifications.i18n import recipient_language, render_template
from apps.notifications.sms import send_transactional_sms

from .models import (
    PasswordResetOTP, PatientProfile, PhoneChangeRequest, PhoneVerificationOTP, SocialAccount,
    UserDevice,
)
from .phone import InvalidPhoneNumber, normalize_az_phone
from .serializers import (
    AccountDeactivateSerializer,
    AccountDeleteSerializer,
    CustomTokenObtainPairSerializer,
    MeSerializer,
    PasswordChangeSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    PatientProfileSerializer,
    PhoneChangeConfirmSerializer,
    PhoneChangeRequestSerializer,
    PhoneVerifyConfirmSerializer,
    PhoneVerifyRequestSerializer,
    RegisterSerializer,
    SocialCompleteSerializer,
    SocialLoginSerializer,
    UserDeviceSerializer,
    build_login_payload,
)
from .social import SocialTokenError, verify_id_token
from .throttles import (
    LoginPhoneRateThrottle,
    LoginRateThrottle,
    PasswordCheckRateThrottle,
    PasswordResetRateThrottle,
    PhoneChangeRateThrottle,
    PhoneVerifyRateThrottle,
    RegisterRateThrottle,
    SocialLoginRateThrottle,
)

User = get_user_model()

_OTP_LIFETIME = timedelta(minutes=10)

# Stateless "prove-identity-then-collect-a-phone" handoff for a first-time
# social sign-up — see SocialLoginView/SocialCompleteView. Signed+timestamped
# with settings.SECRET_KEY (django.core.signing) rather than a DB row: there
# is nothing here worth persisting if the user never completes the second
# step, and this only needs to survive one client round trip.
_SOCIAL_PENDING_SALT = 'users.social.pending'
_SOCIAL_PENDING_MAX_AGE = 15 * 60

# Per-phone-number daily cap on OTP sends, layered on top of the existing
# per-account 60s cooldown and per-IP throttle classes below. Unlike email,
# SMS costs real money per message and is a harassment vector (repeatedly
# texting a phone number that isn't the requester's) — this bounds the
# damage a single phone number can be hit with regardless of how many
# different IPs/accounts are used to request codes for it.
_SMS_DAILY_CAP = 5
_SMS_DAILY_CAP_SECONDS = 24 * 60 * 60


def _sms_daily_cap_exceeded(phone):
    key = f'sms-otp-daily:{phone}'
    count = cache.get(key, 0)
    if count >= _SMS_DAILY_CAP:
        return True
    cache.set(key, count + 1, timeout=_SMS_DAILY_CAP_SECONDS)
    return False


def _send_phone_otp(user, template_key):
    """Generate a PhoneVerificationOTP and SMS it to `user`. Shared by
    RegisterView, PhoneVerifyRequestView and SocialCompleteView — the three
    places a brand-new/unverified phone needs a verification code (as
    opposed to PasswordResetRequestView/PhoneChangeRequestView, which use
    their own OTP models keyed the same way but aren't about phone
    ownership at signup)."""
    if _sms_daily_cap_exceeded(user.phone):
        logger.warning('Daily SMS cap hit for phone %s; skipping OTP send', user.phone)
        return
    otp_code = f'{secrets.randbelow(1_000_000):06d}'
    PhoneVerificationOTP.objects.create(
        user=user,
        code_hash=make_password(otp_code),
        expires_at=timezone.now() + _OTP_LIFETIME,
    )
    try:
        tpl = render_template(template_key, recipient_language(user), code=otp_code)
        send_transactional_sms.delay(user.phone, tpl['body'])
    except Exception:
        logger.exception('Failed to enqueue phone verification SMS')


def _revoke_all_sessions(user, keep_jti=None):
    """Blacklist every outstanding refresh token for a user.

    Called on password change/reset so that a credential change terminates all
    other sessions (OWASP ASVS V3.3). Access tokens are short-lived (15 min) and
    expire on their own; blacklisting refresh tokens stops them being renewed.
    ``keep_jti`` spares one refresh token (the calling device's session).
    """
    from rest_framework_simplejwt.token_blacklist.models import (
        BlacklistedToken,
        OutstandingToken,
    )

    tokens = OutstandingToken.objects.filter(user=user)
    if keep_jti:
        tokens = tokens.exclude(jti=keep_jti)
    for token in tokens:
        BlacklistedToken.objects.get_or_create(token=token)


def _blacklist_jti(user, jti):
    from rest_framework_simplejwt.token_blacklist.models import (
        BlacklistedToken,
        OutstandingToken,
    )

    if not jti:
        return
    for token in OutstandingToken.objects.filter(user=user, jti=jti):
        BlacklistedToken.objects.get_or_create(token=token)


def _detect_refresh_reuse(raw_refresh_token):
    """Reusing a refresh token that was already rotated away means it was
    leaked/stolen — rotation alone only rejects this one request, leaving any
    newer token an attacker already derived from it valid. Revoke every
    outstanding session for the user so that chain is cut too.

    Matches against UserDevice.previous_jti rather than just checking
    blacklist status: a token can be blacklisted for reasons that are
    perfectly legitimate and not reuse at all (e.g. explicit single-device
    revocation), and that looks identical to real reuse from blacklist status
    alone. previous_jti is only ever set by our own rotation bookkeeping
    (_upsert_device), so a match here is an unambiguous signal.

    Decodes with verify=False purely to read the `jti` claim without a full
    signature/expiry check — the match against our own DB is what actually
    confirms reuse, not anything from the unverified decode itself.
    """
    if not raw_refresh_token:
        return
    try:
        jti = RefreshToken(raw_refresh_token, verify=False).payload.get('jti')
    except TokenError:
        return
    if not jti:
        return
    device = UserDevice.objects.filter(previous_jti=jti).select_related('user').first()
    if device is None:
        return
    logger.warning('Refresh token reuse detected for user %s — revoking all sessions', device.user_id)
    _revoke_all_sessions(device.user)


def _request_device_id(request):
    return str(request.headers.get('X-Device-Id') or request.data.get('device_id') or '').strip()


def _upsert_device(user, refresh_token, data):
    """Track the device a refresh token was issued to.

    Upserts by (user, device_id) so each device holds exactly one live jti.
    """
    device_id = str(data.get('device_id') or '').strip()[:255]
    if not device_id:
        return
    new_jti = str(refresh_token['jti'])
    defaults = {'jti': new_jti, 'last_seen_at': timezone.now()}
    device_name = str(data.get('device_name') or '').strip()[:255]
    platform = str(data.get('platform') or '').strip()
    if device_name:
        defaults['device_name'] = device_name
    if platform in (UserDevice.PLATFORM_IOS, UserDevice.PLATFORM_ANDROID):
        defaults['platform'] = platform

    existing_jti = (
        UserDevice.objects.filter(user=user, device_id=device_id)
        .values_list('jti', flat=True)
        .first()
    )
    if existing_jti and existing_jti != new_jti:
        # Rotated, not just re-seen — record what it rotated away from so
        # _detect_refresh_reuse can recognize a replay of it later.
        defaults['previous_jti'] = existing_jti

    UserDevice.objects.update_or_create(
        user=user, device_id=device_id, defaults=defaults
    )
    # No new-device alert channel: accounts are phone-only (email was
    # removed in Task #18) and the account's own phone already gets a
    # receipt-style trail via the OTP codes it requests.


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [RegisterRateThrottle]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        _send_phone_otp(user, 'phone_verification_code_sms')

        return Response(
            {
                'user_id': str(user.id),
                'phone': user.phone,
                'role': user.role,
                'message': err('users.registration_successful', request),
            },
            status=status.HTTP_201_CREATED,
        )


class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer
    throttle_classes = [LoginRateThrottle, LoginPhoneRateThrottle]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except TokenError as e:
            from rest_framework_simplejwt.exceptions import InvalidToken

            raise InvalidToken(e.args[0])
        _upsert_device(serializer.user, serializer.refresh_token, request.data)
        return Response(serializer.validated_data, status=status.HTTP_200_OK)


class CustomTokenRefreshView(TokenRefreshView):
    def post(self, request, *args, **kwargs):
        _detect_refresh_reuse(request.data.get('refresh'))
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            from rest_framework_simplejwt.tokens import AccessToken
            try:
                decoded = AccessToken(response.data['access'])
                # role was encoded as a claim at token creation — no DB query needed
                response.data['role'] = decoded.get('role', '')
                response.data['user_id'] = str(decoded['user_id'])
            except Exception:
                pass
            # Rotation issued a new refresh token — re-point the device record
            # at its jti so per-device revocation always hits the live token.
            try:
                if request.data.get('device_id') and response.data.get('refresh'):
                    new_refresh = RefreshToken(response.data['refresh'])
                    user = User.objects.get(pk=new_refresh['user_id'])
                    _upsert_device(user, new_refresh, request.data)
            except Exception:
                logger.exception('Failed to update device record on token refresh')
        return response


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')
        if not refresh_token:
            return Response(
                {'code': 'token_invalid', 'message': err('users.refresh_token_required', request)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
            # Otherwise the ended session stays in the user's "Active sessions".
            request.user.devices.filter(jti=token['jti']).delete()
        except TokenError:
            return Response(
                {'code': 'token_invalid', 'message': err('users.token_already_blacklisted', request)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _make_pending_social_token(*, provider, provider_uid, email, first_name, last_name, role):
    return signing.dumps(
        {
            'provider': provider,
            'provider_uid': provider_uid,
            'email': email,
            'first_name': first_name,
            'last_name': last_name,
            'role': role,
        },
        salt=_SOCIAL_PENDING_SALT,
    )


class SocialLoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [SocialLoginRateThrottle]

    def post(self, request, provider):
        if provider not in dict(SocialAccount.PROVIDER_CHOICES):
            return Response(
                {'code': 'not_found', 'message': err('users.unsupported_social_provider', request)},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = SocialLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            claims = verify_id_token(provider, serializer.validated_data['id_token'])
        except SocialTokenError as exc:
            return Response(
                {'code': 'social_token_invalid', 'message': err(exc.error_key, request)},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        with transaction.atomic():
            account = (
                SocialAccount.objects
                .select_related('user')
                .filter(provider=provider, provider_uid=claims['provider_uid'])
                .first()
            )
            if account is not None and (
                account.user.is_phone_verified or not account.user.is_active
            ):
                user = account.user
            else:
                # Also taken when the linked account never confirmed its phone:
                # proving a Google/Apple identity says nothing about owning
                # that number, so no session until the sign-up is finished.
                #
                # No SocialAccount linked yet — phone is the unique login
                # identifier, and there is nothing else on a User row that
                # could reliably identify "the same person" (email was
                # removed once the legacy email/password path was fully
                # retired — see Task #18). A brand-new social sign-up always
                # has to collect+verify a phone number first, below.
                pending_token = _make_pending_social_token(
                    provider=provider,
                    provider_uid=claims['provider_uid'],
                    email=claims['email'],
                    first_name=claims['first_name'],
                    last_name=claims['last_name'],
                    role=serializer.validated_data['role'],
                )
                return Response(
                    {
                        'code': 'phone_required',
                        'message': err('users.phone_required_to_finish_signup', request),
                        'pending_social_token': pending_token,
                    },
                    status=status.HTTP_200_OK,
                )

        if not user.is_active:
            return Response(
                {'code': 'invalid_credentials', 'message': err('users.invalid_credentials', request)},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        data, refresh = build_login_payload(
            user, remember_me=serializer.validated_data['remember_me']
        )
        _upsert_device(user, refresh, serializer.validated_data)
        return Response(data)


class SocialCompleteView(APIView):
    """Second step of a first-time social sign-up — see SocialLoginView's
    `phone_required` branch and SocialCompleteSerializer. Creates the User
    (unverified) and SocialAccount, sends a phone verification OTP, and
    returns the same shape RegisterView does so the client drives the rest
    through the exact same verify-phone screen/flow as a password sign-up."""

    permission_classes = [AllowAny]
    throttle_classes = [SocialLoginRateThrottle]

    def post(self, request):
        token = request.data.get('pending_social_token', '')
        try:
            claims = signing.loads(token, salt=_SOCIAL_PENDING_SALT, max_age=_SOCIAL_PENDING_MAX_AGE)
        except signing.BadSignature:
            return Response(
                {'code': 'invalid_token', 'message': err('users.signup_expired', request)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        account = (
            SocialAccount.objects
            .select_related('user')
            .filter(provider=claims['provider'], provider_uid=claims['provider_uid'])
            .first()
        )
        # A sign-up abandoned before its phone was confirmed is resumed rather
        # than duplicated, which also lets the user correct a mistyped number.
        unfinished = account.user if account is not None else None
        if unfinished is not None and (unfinished.is_phone_verified or not unfinished.is_active):
            # Already completed (the pending token was replayed).
            return Response(
                {'code': 'invalid_token', 'message': err('users.signup_expired', request)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SocialCompleteSerializer(
            data=request.data, context={'request': request, 'own_user': unfinished},
        )
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data['phone']

        with transaction.atomic():
            if unfinished is not None:
                user = unfinished
                # Codes already sent went to the previous number.
                user.phone_verification_otps.filter(used=False).update(used=True)
                user.phone = phone
                user.save(update_fields=['phone', 'updated_at'])
            else:
                user = User.objects.create_user(
                    phone=phone,
                    password=None,
                    role=claims['role'],
                    first_name=claims['first_name'],
                    last_name=claims['last_name'],
                    # See RegisterSerializer.create's identical line — same
                    # reasoning: no saved preference exists yet, but the phone
                    # verification OTP sent right below needs a language now.
                    language=resolve_language(request),
                    privacy_consent_accepted_at=timezone.now(),
                    is_phone_verified=False,
                )
                SocialAccount.objects.create(
                    user=user, provider=claims['provider'], provider_uid=claims['provider_uid'],
                    email=claims['email'],
                )

        _send_phone_otp(user, 'phone_verification_code_sms')

        return Response(
            {
                'user_id': str(user.id),
                'phone': user.phone,
                'role': user.role,
                'message': err('users.registration_successful', request),
            },
            status=status.HTTP_201_CREATED,
        )


class DeviceListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = UserDeviceSerializer(
            request.user.devices.all(),
            many=True,
            context={'current_device_id': _request_device_id(request)},
        )
        return Response(serializer.data)


class DeviceDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        try:
            device = request.user.devices.get(pk=pk)
        except UserDevice.DoesNotExist:
            return Response(
                {'code': 'not_found', 'message': err('users.device_not_found', request)},
                status=status.HTTP_404_NOT_FOUND,
            )
        _blacklist_jti(request.user, device.jti)
        device.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class DeviceRevokeAllView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        current_device_id = _request_device_id(request)
        keep_jti = None
        if current_device_id:
            current = request.user.devices.filter(device_id=current_device_id).first()
            if current is not None:
                keep_jti = current.jti
        _revoke_all_sessions(request.user, keep_jti=keep_jti)
        devices = request.user.devices.all()
        if current_device_id:
            devices = devices.exclude(device_id=current_device_id)
        devices.delete()
        return Response({'message': err('users.other_sessions_revoked', request)})


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = MeSerializer(request.user, context={'request': request})
        return Response(serializer.data)

    def patch(self, request):
        serializer = MeSerializer(request.user, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(MeSerializer(request.user, context={'request': request}).data)


class PatientProfileView(APIView):
    permission_classes = [IsPatient]

    def get(self, request):
        profile, _ = PatientProfile.objects.get_or_create(user=request.user)
        return Response(PatientProfileSerializer(profile, context={'request': request}).data)

    def patch(self, request):
        profile, _ = PatientProfile.objects.get_or_create(user=request.user)
        serializer = PatientProfileSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(PatientProfileSerializer(profile, context={'request': request}).data)


class PasswordChangeView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PasswordCheckRateThrottle]

    def post(self, request):
        serializer = PasswordChangeSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data['new_password'])
        request.user.save()

        # Revoke every outstanding session, not just the token in this request,
        # so a password change fully logs out other devices.
        _revoke_all_sessions(request.user)

        return Response({'message': err('users.password_changed', request)})


class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRateThrottle]

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            phone = normalize_az_phone(serializer.validated_data['phone'])
            user = User.objects.get(phone=phone)

            # Cooldown: skip creation if an OTP already exists that was issued
            # less than 60 s ago (expires_at > now + 9 min ⟺ created_at > now - 1 min).
            if not user.password_reset_otps.filter(
                used=False,
                expires_at__gt=timezone.now() + timedelta(minutes=9),
            ).exists() and not _sms_daily_cap_exceeded(user.phone):
                # Invalidate any previous unused OTPs for this user
                user.password_reset_otps.filter(used=False).update(used=True)

                otp_code = f'{secrets.randbelow(1_000_000):06d}'
                PasswordResetOTP.objects.create(
                    user=user,
                    code_hash=make_password(otp_code),
                    expires_at=timezone.now() + _OTP_LIFETIME,
                )
                try:
                    tpl = render_template(
                        'password_reset_code_sms', recipient_language(user), code=otp_code
                    )
                    send_transactional_sms.delay(user.phone, tpl['body'])
                except Exception:
                    logger.exception('Failed to enqueue password reset SMS')
        except (InvalidPhoneNumber, User.DoesNotExist):
            pass

        return Response({'message': err('users.reset_code_sent_if_exists', request)})


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRateThrottle]

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = serializer.validated_data['user']
        otp = serializer.validated_data['otp']
        new_password = serializer.validated_data['new_password']

        with transaction.atomic():
            # Re-fetch with a row lock to prevent two concurrent requests from
            # both consuming the same OTP (TOCTOU race condition).
            try:
                locked_otp = (
                    PasswordResetOTP.objects
                    .select_for_update()
                    .get(pk=otp.pk, used=False, expires_at__gt=timezone.now())
                )
            except PasswordResetOTP.DoesNotExist:
                return Response(
                    {'code': 'validation_error', 'errors': {'code': [err('users.invalid_or_expired_code', request)]}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            locked_otp.used = True
            locked_otp.save(update_fields=['used'])
            user.set_password(new_password)
            user.save()
            if not user.is_phone_verified:
                # Someone else may have signed up with this number through
                # their own Google/Apple account. Whoever holds the phone is
                # taking it over now; that link must not survive.
                user.social_accounts.all().delete()
            # A reset is the account-recovery path — terminate any sessions an
            # attacker may already hold.
            _revoke_all_sessions(user)

        return Response({'message': err('users.password_reset_successful', request)})


class PhoneVerifyRequestView(APIView):
    """Resends the registration verification code — RegisterView/
    SocialCompleteView already send one on signup, this covers "I didn't
    get it" / an expired code. AllowAny + a generic response either way
    (mirrors PasswordResetRequestView) since the caller isn't authenticated
    yet."""

    permission_classes = [AllowAny]
    throttle_classes = [PhoneVerifyRateThrottle]

    def post(self, request):
        serializer = PhoneVerifyRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            phone = normalize_az_phone(serializer.validated_data['phone'])
            user = User.objects.get(phone=phone)
            if not user.is_phone_verified:
                # Cooldown: skip creation if a code already exists that was
                # issued less than 60 s ago (same shape as PasswordResetRequestView).
                if not user.phone_verification_otps.filter(
                    used=False,
                    expires_at__gt=timezone.now() + timedelta(minutes=9),
                ).exists():
                    user.phone_verification_otps.filter(used=False).update(used=True)
                    _send_phone_otp(user, 'phone_verification_code_sms')
        except (InvalidPhoneNumber, User.DoesNotExist):
            pass

        return Response({'message': err('users.verify_code_sent_if_exists', request)})


class PhoneVerifyConfirmView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [PhoneVerifyRateThrottle]

    def post(self, request):
        serializer = PhoneVerifyConfirmSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = serializer.validated_data['user']
        otp = serializer.validated_data['otp']

        with transaction.atomic():
            # Re-fetch with a row lock — same TOCTOU guard as PasswordResetConfirmView.
            try:
                locked_otp = (
                    PhoneVerificationOTP.objects
                    .select_for_update()
                    .get(pk=otp.pk, used=False, expires_at__gt=timezone.now())
                )
            except PhoneVerificationOTP.DoesNotExist:
                return Response(
                    {'code': 'validation_error', 'errors': {'code': [err('users.invalid_or_expired_code', request)]}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            locked_otp.used = True
            locked_otp.save(update_fields=['used'])
            user.is_phone_verified = True
            user.save(update_fields=['is_phone_verified'])

        # Verifying is also proof of login intent — sign the user straight
        # in rather than sending them back to the login form, same as social
        # login's implicit "prove identity → get a session" shape.
        data, refresh = build_login_payload(user)
        _upsert_device(user, refresh, request.data)
        return Response(data)


class AccountDeactivateView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PasswordCheckRateThrottle]

    def post(self, request):
        serializer = AccountDeactivateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        request.user.is_active = False
        request.user.save(update_fields=['is_active'])
        # Deactivation terminates everything, including the current session —
        # no keep_jti. Reactivation is manual (Django admin).
        _revoke_all_sessions(request.user)
        return Response({'message': err('users.account_deactivated', request)})


class AccountDeleteView(APIView):
    """Permanent, irreversible account deletion — a separate, heavier
    action from AccountDeactivateView above (see that view's docstring
    comment: deactivation is meant to be manually reversible via the
    Django admin; this is not reversible by any path). Re-authenticates
    via AccountDeleteSerializer exactly like deactivation does, then hands
    off to apps.users.services.delete_account for the full erase/
    anonymize/cascade — see that module for the per-model reasoning."""
    permission_classes = [IsAuthenticated]
    throttle_classes = [PasswordCheckRateThrottle]

    def post(self, request):
        serializer = AccountDeleteSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        from .services import delete_account
        delete_account(request.user, reason='user_requested')
        return Response({'message': err('users.account_deleted', request)})


class PhoneChangeRequestView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PhoneChangeRateThrottle]

    def post(self, request):
        serializer = PhoneChangeRequestSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        new_phone = serializer.validated_data['new_phone']

        # Cooldown: skip creation if a code already exists that was issued
        # less than 60 s ago (expires_at > now + 9 min ⟺ created_at > now - 1 min).
        if not request.user.phone_change_requests.filter(
            used=False,
            expires_at__gt=timezone.now() + timedelta(minutes=9),
        ).exists() and not _sms_daily_cap_exceeded(new_phone):
            # Invalidate any previous unused codes for this user
            request.user.phone_change_requests.filter(used=False).update(used=True)

            code = f'{secrets.randbelow(1_000_000):06d}'
            PhoneChangeRequest.objects.create(
                user=request.user,
                new_phone=new_phone,
                code_hash=make_password(code),
                expires_at=timezone.now() + _OTP_LIFETIME,
            )
            try:
                # The code goes to the new number — receiving it proves
                # ownership of that number. Same user, so their current
                # language preference applies.
                tpl = render_template(
                    'phone_change_code_sms', recipient_language(request.user), code=code
                )
                send_transactional_sms.delay(new_phone, tpl['body'])
            except Exception:
                logger.exception('Failed to enqueue phone change code')

        return Response({'message': err('users.phone_change_code_sent', request)})


class PhoneChangeConfirmView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [PhoneChangeRateThrottle]

    def post(self, request):
        serializer = PhoneChangeConfirmSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        change_request = serializer.validated_data['change_request']

        old_phone = request.user.phone
        with transaction.atomic():
            # Re-fetch with a row lock to prevent two concurrent requests from
            # both consuming the same code (TOCTOU race condition).
            try:
                locked = (
                    PhoneChangeRequest.objects
                    .select_for_update()
                    .get(pk=change_request.pk, used=False, expires_at__gt=timezone.now())
                )
            except PhoneChangeRequest.DoesNotExist:
                return Response(
                    {'code': 'validation_error', 'errors': {'code': [err('users.invalid_or_expired_code', request)]}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            locked.used = True
            locked.save(update_fields=['used'])
            # The number may have been claimed by another account between
            # request and confirm — re-check before hitting the unique constraint.
            if User.objects.exclude(pk=request.user.pk).filter(phone=locked.new_phone).exists():
                return Response(
                    {
                        'code': 'validation_error',
                        'errors': {'new_phone': [err('users.phone_already_registered', request)]},
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            request.user.phone = locked.new_phone
            request.user.save(update_fields=['phone'])
            # A phone change is a credential change — terminate all sessions;
            # the user signs in again with the new number.
            _revoke_all_sessions(request.user)

        if old_phone:
            try:
                # Alert goes to the old number, but it is the same account
                # owner — their language preference is unchanged by the move.
                tpl = render_template(
                    'phone_changed_sms', recipient_language(request.user), new_phone=locked.new_phone
                )
                send_transactional_sms.delay(old_phone, tpl['body'])
            except Exception:
                logger.exception('Failed to enqueue phone change alert for user %s', request.user.pk)

        return Response({'message': err('users.phone_changed_successfully', request), 'phone': request.user.phone})


class AvatarUploadView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]
    throttle_scope = 'file_upload'

    def post(self, request):
        file = request.FILES.get('avatar')
        if not file:
            raise ValidationError({'avatar': err('common.no_file_provided', request)})
        if file.size > 5 * 1024 * 1024:
            raise ValidationError({'avatar': err('common.file_too_large', request, max_mb=5)})
        # Validate actual file bytes — content_type is user-controlled and can be spoofed.
        try:
            img = Image.open(BytesIO(file.read()))
            if img.format not in ('JPEG', 'PNG'):
                raise ValidationError({'avatar': err('common.jpeg_png_only', request)})
            # Force full pixel decode — verify() only checks the header and
            # would pass specially crafted files that fail on actual decode.
            img.load()
            extension = 'jpg' if img.format == 'JPEG' else 'png'
        except ValidationError:
            raise
        except Exception:
            raise ValidationError({'avatar': err('common.jpeg_png_only', request)})
        finally:
            file.seek(0)

        # Discard the client-supplied filename/extension now that the real
        # type is known — same fix as diploma uploads.
        randomize_upload_filename(file, extension)

        # Remove the previous avatar so replaced files don't accumulate in storage.
        old_avatar = request.user.avatar
        request.user.avatar = file
        request.user.save(update_fields=['avatar'])
        if old_avatar and old_avatar.name and old_avatar.name != request.user.avatar.name:
            try:
                old_avatar.delete(save=False)
            except Exception:
                logger.warning('Failed to delete replaced avatar %s', old_avatar.name)

        if request.user.avatar:
            url = request.user.avatar.url
            if not url.startswith(('http://', 'https://')):
                url = request.build_absolute_uri(url)
            avatar_url = url
        else:
            avatar_url = None
        return Response({'avatar_url': avatar_url})

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import F
from django.utils import timezone
import re
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenObtainSerializer
from rest_framework_simplejwt.settings import api_settings
from django.contrib.auth.models import update_last_login

from apps.core.i18n import CITY_CHOICES, city_label, city_region, region_label
from apps.core.i18n.errors import err, resolve_language
from apps.subscriptions.entitlements import subscription_summary
from apps.subscriptions.models import Subscription

from .i18n import specialization_label, viewer_language
from .models import (
    DoctorProfile, PatientProfile, PasswordResetOTP, PhoneChangeRequest, PhoneVerificationOTP,
    UserDevice,
)
from .phone import InvalidPhoneNumber, normalize_az_phone
from .tokens import MedalizeRefreshToken

User = get_user_model()

_PASSWORD_RE = re.compile(r'^(?=.*[A-Za-z])(?=.*\d).{8,}$')
# Precomputed dummy hash for constant-time OTP verification (prevents timing attacks)
_DUMMY_OTP_HASH = make_password('000000')


def _validate_phone(value, context=None):
    """Normalize+validate a phone number as an Azerbaijani mobile number
    (apps.users.phone.normalize_az_phone). Used wherever a phone is being
    *set* (registration, phone change) — as opposed to being used purely as
    a lookup key (login, password reset), where an unparseable value should
    just fail to match any user rather than surface a distinct error (see
    the OTP-request/confirm serializers below)."""
    try:
        return normalize_az_phone(value)
    except InvalidPhoneNumber as exc:
        raise serializers.ValidationError(err(exc.error_key, context)) from exc


def _validate_new_phone(value, context=None, own_user=None):
    """_validate_phone plus a uniqueness check — shared by every serializer
    that's claiming a phone number for an account (registration, social
    sign-up completion, phone change). `own_user` is an account allowed to
    hold the number already."""
    normalized = _validate_phone(value, context)
    taken = User.objects.filter(phone=normalized)
    if own_user is not None:
        taken = taken.exclude(pk=own_user.pk)
    if taken.exists():
        raise serializers.ValidationError(err('users.phone_already_registered', context))
    return normalized


def build_login_payload(user, remember_me=False):
    """Issue a JWT pair for a user and build the standard login response body.

    Shared by password login and social login so both flows return an
    identical payload. Returns (data, refresh_token).
    """
    refresh = MedalizeRefreshToken.for_user(user, remember_me=remember_me)
    data = {
        'refresh': str(refresh),
        'access': str(refresh.access_token),
    }

    if api_settings.UPDATE_LAST_LOGIN:
        update_last_login(None, user)

    data['role'] = user.role
    data['user_id'] = str(user.id)
    data['phone'] = user.phone
    data['first_name'] = user.first_name
    data['last_name'] = user.last_name

    if user.role == User.ROLE_DOCTOR:
        try:
            profile = user.doctor_profile
            data['onboarding_complete'] = profile.onboarding_complete
            data['is_verified'] = profile.is_verified
        except DoctorProfile.DoesNotExist:
            data['onboarding_complete'] = False
            data['is_verified'] = False
        try:
            subscription = user.subscription
        except Subscription.DoesNotExist:
            subscription = None
        data['subscription'] = subscription_summary(subscription)
    elif user.role == User.ROLE_HOSPITAL:
        data['onboarding_complete'] = True
        hospital = getattr(user, 'hospital', None)
        # Overloads is_verified with the hospital's claim approval state —
        # the mobile client's role-agnostic "isVerified" gate check (see
        # app_router.dart's _homeFor) reads this the same way it reads a
        # doctor's is_verified, so the hospital pending-approval screen can
        # reuse that gate instead of needing a parallel field/branch there.
        data['is_verified'] = hospital.claim_status == hospital.CLAIM_APPROVED if hospital else False
        data['hospital'] = {
            'id': str(hospital.id), 'name': hospital.name, 'claim_status': hospital.claim_status,
        } if hospital else None
        try:
            subscription = user.subscription
        except Subscription.DoesNotExist:
            subscription = None
        data['subscription'] = subscription_summary(subscription, role=User.ROLE_HOSPITAL)
    else:
        data['onboarding_complete'] = True
        data['is_verified'] = None

    return data, refresh


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    remember_me = serializers.BooleanField(default=False, write_only=True)

    def validate(self, attrs):
        remember_me = attrs.pop('remember_me', False)
        # Normalize before the parent's authenticate() call so login accepts
        # any input shape (local/national/international) that resolves to
        # the same E.164 value the account was registered/stored under —
        # authenticate() does an exact-match lookup on USERNAME_FIELD.
        # Leave unparseable input as-is; the parent's lookup then just fails
        # to match any user, which is the correct "invalid credentials"
        # outcome — no reason to special-case a distinct format error here.
        try:
            attrs[User.USERNAME_FIELD] = normalize_az_phone(attrs.get(User.USERNAME_FIELD, ''))
        except InvalidPhoneNumber:
            pass
        # Authenticate via grandparent only — skips TokenObtainPairSerializer.get_token,
        # so exactly one outstanding token is created below instead of two.
        super(TokenObtainPairSerializer, self).validate(attrs)
        if not self.user.is_phone_verified:
            # Raised (not a plain ValidationError) so custom_exception_handler's
            # dict-detail branch surfaces the distinct 'phone_not_verified' code
            # instead of the generic 'validation_error' shape — see B-H3 in
            # the phase-3 audit and RegisterView, which sends the code being
            # asked for here.
            raise AuthenticationFailed({
                'code': 'phone_not_verified',
                'message': err('users.phone_not_verified', self.context),
                'phone': self.user.phone,
            })
        data, refresh = build_login_payload(self.user, remember_me=remember_me)
        self.refresh_token = refresh
        return data


class RegisterSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)
    password = serializers.CharField(write_only=True, max_length=128)
    password_confirm = serializers.CharField(write_only=True, max_length=128)
    role = serializers.ChoiceField(choices=User.ROLE_CHOICES)
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    # Must be explicitly true — this is the written consent Azerbaijan's Law
    # on Personal Data requires for special-category data (health data is
    # one), not a generic "I agree to Terms" checkbox. The mobile app's
    # registration screen disables submission until this is checked; the
    # backend re-validates it rather than trusting client-side UI state.
    privacy_consent = serializers.BooleanField(write_only=True)

    # Hospital-only — required (see validate()) only when role='hospital'.
    # Either `hospital_id` (claiming an existing registry entry the picker
    # found) OR `hospital_name`+`hospital_city` (no match — create a new
    # entry, same as a doctor's "add your variant") must be given; see
    # apps.hospitals.services.claim_or_create_hospital.
    hospital_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    hospital_name = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    hospital_city = serializers.ChoiceField(choices=CITY_CHOICES, required=False, allow_blank=True, default='')
    hospital_address = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')

    def validate_privacy_consent(self, value):
        if not value:
            raise serializers.ValidationError(err('users.privacy_consent_required', self.context))
        return value

    def validate_phone(self, value):
        return _validate_new_phone(value, self.context)

    def validate_password(self, value):
        if not _PASSWORD_RE.match(value):
            raise serializers.ValidationError(err('users.password_requirements', self.context))
        return value

    def validate(self, attrs):
        if attrs['password'] != attrs['password_confirm']:
            raise serializers.ValidationError(
                {'password_confirm': err('users.passwords_dont_match', self.context)}
            )
        if attrs['role'] == User.ROLE_HOSPITAL:
            has_claim = attrs.get('hospital_id') is not None
            has_new = bool(attrs.get('hospital_name')) and bool(attrs.get('hospital_city'))
            if not has_claim and not has_new:
                raise serializers.ValidationError({
                    'hospital_name': err('users.hospital_selection_required', self.context),
                })
        return attrs

    def create(self, validated_data):
        validated_data.pop('password_confirm')
        validated_data.pop('privacy_consent')
        password = validated_data.pop('password')
        hospital_id = validated_data.pop('hospital_id', None)
        hospital_name = validated_data.pop('hospital_name', '')
        hospital_city = validated_data.pop('hospital_city', '')
        hospital_address = validated_data.pop('hospital_address', '')

        with transaction.atomic():
            user = User.objects.create_user(
                password=password,
                privacy_consent_accepted_at=timezone.now(),
                is_phone_verified=False,
                # Resolved from Accept-Language (sent by the mobile app's Dio
                # interceptor) rather than left at the model default — this
                # user has no saved preference yet, but the very first OTP
                # SMS (_send_phone_otp, called right after this returns)
                # already needs *a* language, and the request's live UI
                # language is the only signal available at this point.
                language=resolve_language(self.context.get('request')),
                **validated_data,
            )
            if user.role == User.ROLE_HOSPITAL:
                # Imported here, not at module top: apps.hospitals.services
                # already imports apps.subscriptions.entitlements, and this
                # keeps apps.users free of a module-level dependency on
                # apps.hospitals for the (common) non-hospital registration
                # path.
                from apps.hospitals.services import claim_or_create_hospital
                claim_or_create_hospital(
                    user,
                    hospital_id=hospital_id,
                    name=hospital_name,
                    city=hospital_city,
                    address=hospital_address,
                    context=self.context,
                )
        return user


class PatientProfileSerializer(serializers.ModelSerializer):
    city_display = serializers.SerializerMethodField()
    region_display = serializers.SerializerMethodField()

    class Meta:
        model = PatientProfile
        fields = [
            'date_of_birth', 'blood_type', 'address', 'city', 'city_display',
            'region', 'region_display', 'allergies', 'chronic_conditions', 'medications',
        ]
        read_only_fields = ['region']

    def get_city_display(self, obj):
        return city_label(obj.city, viewer_language(self.context)) if obj.city else ''

    def get_region_display(self, obj):
        return region_label(obj.region, viewer_language(self.context)) if obj.region else ''

    def update(self, instance, validated_data):
        if 'city' in validated_data:
            validated_data['region'] = city_region(validated_data['city']) or ''
        return super().update(instance, validated_data)


class DoctorProfileSerializer(serializers.ModelSerializer):
    specialization = serializers.ChoiceField(
        choices=DoctorProfile.SPECIALIZATION_CHOICES,
        allow_blank=False,
    )
    specialization_display = serializers.SerializerMethodField()

    class Meta:
        model = DoctorProfile
        fields = [
            'specialization', 'specialization_display', 'license_number', 'bio',
            'slot_duration_min', 'consultation_fee', 'cancellation_window_hours',
        ]

    def get_specialization_display(self, obj):
        return specialization_label(obj.specialization, viewer_language(self.context))


class MeSerializer(serializers.ModelSerializer):
    user_id = serializers.UUIDField(source='id', read_only=True)

    class Meta:
        model = User
        fields = ['user_id', 'phone', 'role', 'first_name', 'last_name', 'language']
        # phone is the login identifier — changing it goes through the
        # PhoneChangeRequestView/PhoneChangeConfirmView OTP flow (like email
        # used to), not a plain PATCH, so a new number is verified before it
        # becomes usable to log in.
        read_only_fields = ['user_id', 'phone', 'role']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['user_id'] = str(data['user_id'])
        request = self.context.get('request')
        if instance.avatar:
            url = instance.avatar.url
            if request and not url.startswith(('http://', 'https://')):
                url = request.build_absolute_uri(url)
            data['avatar_url'] = url
        else:
            data['avatar_url'] = None

        if instance.role == User.ROLE_DOCTOR:
            try:
                profile = instance.doctor_profile
                data['is_verified'] = profile.is_verified
                data['onboarding_step'] = profile.onboarding_step
                data['onboarding_complete'] = profile.onboarding_complete
                data['profile'] = DoctorProfileSerializer(profile, context={'request': request}).data
            except DoctorProfile.DoesNotExist:
                data['is_verified'] = False
                data['onboarding_step'] = 1
                data['onboarding_complete'] = False
                data['profile'] = {}
            try:
                subscription = instance.subscription
            except Subscription.DoesNotExist:
                subscription = None
            data['subscription'] = subscription_summary(subscription)
        elif instance.role == User.ROLE_HOSPITAL:
            from apps.hospitals.serializers import HospitalProfileSerializer
            hospital = getattr(instance, 'hospital', None)
            data['is_verified'] = hospital.claim_status == hospital.CLAIM_APPROVED if hospital else False
            data['onboarding_step'] = 1
            data['onboarding_complete'] = True
            data['profile'] = (
                HospitalProfileSerializer(hospital, context={'request': request}).data if hospital else {}
            )
            try:
                subscription = instance.subscription
            except Subscription.DoesNotExist:
                subscription = None
            data['subscription'] = subscription_summary(subscription, role=User.ROLE_HOSPITAL)
        else:
            try:
                profile = instance.patient_profile
                data['profile'] = PatientProfileSerializer(profile).data
            except PatientProfile.DoesNotExist:
                data['profile'] = {}

        return data


class PasswordChangeSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True, max_length=128)
    new_password = serializers.CharField(write_only=True, max_length=128)

    def validate_new_password(self, value):
        if not _PASSWORD_RE.match(value):
            raise serializers.ValidationError(err('users.password_requirements', self.context))
        return value

    def validate(self, attrs):
        user = self.context['request'].user
        if not user.check_password(attrs['old_password']):
            raise serializers.ValidationError({'old_password': err('users.password_incorrect', self.context)})
        return attrs


class SocialLoginSerializer(serializers.Serializer):
    id_token = serializers.CharField()
    device_id = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    device_name = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    platform = serializers.ChoiceField(
        choices=UserDevice.PLATFORM_CHOICES, required=False, allow_blank=True, default=''
    )
    role = serializers.ChoiceField(
        choices=User.ROLE_CHOICES, required=False, default=User.ROLE_PATIENT
    )
    remember_me = serializers.BooleanField(default=False)


class SocialCompleteSerializer(serializers.Serializer):
    """Second step of a first-time social sign-up (see SocialCompleteView):
    the OAuth token already proved the user's identity to the provider, but
    phone+OTP accounts require a verified phone number before a User row
    can exist at all (phone is the unique login identifier), so a brand new
    social sign-up can't create one in a single round trip the way an
    existing-account social login can."""

    pending_social_token = serializers.CharField()
    phone = serializers.CharField(max_length=20)

    def validate_phone(self, value):
        return _validate_new_phone(value, self.context, own_user=self.context.get('own_user'))


class UserDeviceSerializer(serializers.ModelSerializer):
    is_current = serializers.SerializerMethodField()

    class Meta:
        model = UserDevice
        fields = ['id', 'device_id', 'device_name', 'platform', 'last_seen_at', 'created_at', 'is_current']

    def get_is_current(self, obj):
        current_device_id = self.context.get('current_device_id', '')
        return bool(current_device_id) and obj.device_id == current_device_id


class PasswordResetRequestSerializer(serializers.Serializer):
    # Deliberately not run through _validate_phone: an unparseable value
    # should just fail to match any user in the view (same generic "if that
    # number exists..." response either way), not surface a distinct format
    # error that would help an attacker distinguish "bad format" from
    # "valid format, no account" pre-enumeration.
    phone = serializers.CharField(max_length=20)


class PhoneVerifyRequestSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)


class PhoneVerifyConfirmSerializer(serializers.Serializer):
    """Same shape and timing-attack precautions as
    PasswordResetConfirmSerializer below, minus the password field — this
    only flips User.is_phone_verified, see PhoneVerifyConfirmView."""

    phone = serializers.CharField(max_length=20)
    code = serializers.CharField(max_length=6, min_length=6)

    def validate(self, attrs):
        try:
            phone = normalize_az_phone(attrs['phone'])
            user = User.objects.get(phone=phone)
        except (InvalidPhoneNumber, User.DoesNotExist):
            check_password(attrs['code'], _DUMMY_OTP_HASH)
            raise serializers.ValidationError({'code': err('users.invalid_or_expired_code', self.context)})

        otp = (
            PhoneVerificationOTP.objects
            .filter(user=user, used=False, expires_at__gt=timezone.now())
            .first()
        )
        code_hash = otp.code_hash if otp is not None else _DUMMY_OTP_HASH
        valid = check_password(attrs['code'], code_hash)

        if otp is None or not valid:
            if otp is not None:
                PhoneVerificationOTP.objects.filter(pk=otp.pk).update(attempts=F('attempts') + 1)
                if otp.attempts + 1 >= PhoneVerificationOTP.MAX_ATTEMPTS:
                    PhoneVerificationOTP.objects.filter(pk=otp.pk).update(used=True)
            raise serializers.ValidationError({'code': err('users.invalid_or_expired_code', self.context)})

        attrs['user'] = user
        attrs['otp'] = otp
        return attrs


class AccountDeactivateSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True, max_length=128)

    def validate_password(self, value):
        if not self.context['request'].user.check_password(value):
            raise serializers.ValidationError(err('users.password_incorrect', self.context))
        return value


class AccountDeleteSerializer(serializers.Serializer):
    """Re-authentication for permanent account deletion — same shape and
    same validation as AccountDeactivateSerializer, kept as its own class
    rather than reused because deletion is a materially different,
    irreversible action (see apps.users.services.delete_account) that
    deserves an explicit, independently-evolvable serializer even though
    the two happen to validate identically today."""
    password = serializers.CharField(write_only=True, max_length=128)

    def validate_password(self, value):
        if not self.context['request'].user.check_password(value):
            raise serializers.ValidationError(err('users.password_incorrect', self.context))
        return value


class PhoneChangeRequestSerializer(serializers.Serializer):
    new_phone = serializers.CharField(max_length=20)
    password = serializers.CharField(write_only=True, max_length=128)

    def validate_password(self, value):
        if not self.context['request'].user.check_password(value):
            raise serializers.ValidationError(err('users.password_incorrect', self.context))
        return value

    def validate_new_phone(self, value):
        normalized = _validate_phone(value, self.context)
        user = self.context['request'].user
        if User.objects.exclude(pk=user.pk).filter(phone=normalized).exists():
            raise serializers.ValidationError(err('users.phone_already_registered', self.context))
        return normalized


class PhoneChangeConfirmSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=6, min_length=6)

    def validate(self, attrs):
        user = self.context['request'].user
        change_request = (
            PhoneChangeRequest.objects
            .filter(user=user, used=False, expires_at__gt=timezone.now())
            .first()
        )
        # Always call check_password (even when no request exists) so response
        # time is constant regardless of whether an active code exists —
        # prevents timing attacks.
        code_hash = change_request.code_hash if change_request is not None else _DUMMY_OTP_HASH
        valid = check_password(attrs['code'], code_hash)

        if change_request is None or not valid:
            if change_request is not None:
                # Count the failed guess and retire the code once the per-account
                # attempt cap is reached, so a leaked/guessable code can't be
                # brute-forced across rotating IPs.
                PhoneChangeRequest.objects.filter(pk=change_request.pk).update(attempts=F('attempts') + 1)
                if change_request.attempts + 1 >= PhoneChangeRequest.MAX_ATTEMPTS:
                    PhoneChangeRequest.objects.filter(pk=change_request.pk).update(used=True)
            raise serializers.ValidationError({'code': err('users.invalid_or_expired_code', self.context)})

        attrs['change_request'] = change_request
        return attrs


class PasswordResetConfirmSerializer(serializers.Serializer):
    phone = serializers.CharField(max_length=20)
    code = serializers.CharField(max_length=6, min_length=6)
    new_password = serializers.CharField(write_only=True, max_length=128)

    def validate_new_password(self, value):
        if not _PASSWORD_RE.match(value):
            raise serializers.ValidationError(err('users.password_requirements', self.context))
        return value

    def validate(self, attrs):
        try:
            phone = normalize_az_phone(attrs['phone'])
            user = User.objects.get(phone=phone)
        except (InvalidPhoneNumber, User.DoesNotExist):
            # Always hash even on unknown/unparseable phone so response time
            # is constant regardless of whether the account exists —
            # prevents user enumeration.
            check_password(attrs['code'], _DUMMY_OTP_HASH)
            raise serializers.ValidationError({'code': err('users.invalid_or_expired_code', self.context)})

        otp = (
            PasswordResetOTP.objects
            .filter(user=user, used=False, expires_at__gt=timezone.now())
            .first()
        )
        # Always call check_password (even when otp is None) so response time
        # is constant regardless of whether an OTP exists — prevents timing attacks.
        code_hash = otp.code_hash if otp is not None else _DUMMY_OTP_HASH
        valid = check_password(attrs['code'], code_hash)

        if otp is None or not valid:
            if otp is not None:
                # Count the failed guess and retire the code once the per-account
                # attempt cap is reached, so a leaked/guessable code can't be
                # brute-forced across rotating IPs.
                PasswordResetOTP.objects.filter(pk=otp.pk).update(attempts=F('attempts') + 1)
                if otp.attempts + 1 >= PasswordResetOTP.MAX_ATTEMPTS:
                    PasswordResetOTP.objects.filter(pk=otp.pk).update(used=True)
            raise serializers.ValidationError({'code': err('users.invalid_or_expired_code', self.context)})

        attrs['user'] = user
        attrs['otp'] = otp
        return attrs

import logging
import uuid
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.core.i18n import CITY_CHOICES, SUPPORTED_LANGUAGES
from apps.users.phone import normalize_az_phone

logger = logging.getLogger(__name__)

# Display names for User.LANGUAGE_CHOICES below (Django admin only — the
# app itself only ever shows the code, never this label). Module-level
# because a list comprehension inside a class body can't see other class-body
# names (its own separate scope), only SUPPORTED_LANGUAGES via the `for`
# clause's iterable, which IS evaluated in the enclosing scope.
_LANGUAGE_NAMES = {
    'en': 'English', 'ru': 'Russian', 'az': 'Azerbaijani',
    'tr': 'Turkish', 'fr': 'French', 'zh': 'Chinese',
}


def diploma_storage():
    """Storage for doctor diplomas. Uses Cloudinary's private/authenticated
    raw storage (handles any file type — PDF, docs, images, signed URLs
    only) when Cloudinary is configured, else the default local storage. A
    callable keeps the migration stable across environments regardless of
    which backend is active."""
    from django.conf import settings

    if getattr(settings, 'USE_CLOUDINARY', False):
        from apps.core.storage import PrivateRawCloudinaryStorage

        return PrivateRawCloudinaryStorage()
    from django.core.files.storage import default_storage

    return default_storage


class UserManager(BaseUserManager):
    def create_user(self, phone, password=None, **extra_fields):
        if not phone:
            raise ValueError('Phone is required')
        phone = normalize_az_phone(phone)
        user = self.model(phone=phone, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, phone, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('is_active', True)
        extra_fields.setdefault('is_phone_verified', True)
        if extra_fields.get('is_staff') is not True:
            raise ValueError('Superuser must have is_staff=True.')
        if extra_fields.get('is_superuser') is not True:
            raise ValueError('Superuser must have is_superuser=True.')
        return self.create_user(phone, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    ROLE_DOCTOR = 'doctor'
    ROLE_PATIENT = 'patient'
    ROLE_HOSPITAL = 'hospital'
    ROLE_CHOICES = [
        (ROLE_DOCTOR, 'Doctor'),
        (ROLE_PATIENT, 'Patient'),
        (ROLE_HOSPITAL, 'Hospital'),
    ]

    # Codes match the mobile AppLocale codes and the keys in the i18n JSON
    # registries (apps/notifications/i18n, apps/users/i18n, apps/core/i18n/
    # errors.json). SUPPORTED_LANGUAGES is the single source of truth for the
    # code list itself, shared with apps.family's consent-page language guard
    # and apps.core.i18n.errors' Accept-Language resolver.
    LANGUAGE_CHOICES = [(code, _LANGUAGE_NAMES[code]) for code in SUPPORTED_LANGUAGES]

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._original_is_active = instance.is_active
        return instance

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    # The login identifier (USERNAME_FIELD below). Stored E.164-normalized
    # (apps.users.phone.normalize_az_phone) — always '+994XXXXXXXXX' for a
    # verified/registerable account. Nullable at the DB level only to avoid
    # a destructive backfill of pre-migration rows that never collected a
    # phone number; every *new* row is required to set it (see
    # RegisterSerializer/UserManager.create_user, both of which reject a
    # missing/invalid phone before this constraint is ever tested).
    phone = models.CharField(max_length=20, unique=True, null=True, blank=True)
    avatar = models.ImageField(upload_to='avatars/', null=True, blank=True)
    # Indexed: filtered on nearly every doctor-facing search/booking query.
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, db_index=True)
    # Preferred UI/notification language, kept in sync by the mobile app.
    language = models.CharField(max_length=5, choices=LANGUAGE_CHOICES, default='en')
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    # Gates login (see CustomTokenObtainPairSerializer.validate) — an
    # anti-fraud measure against bots farming throwaway patient accounts to
    # self-review doctors (see B-H3 in the phase-3 audit). A brand-new
    # social sign-up (SocialCompleteView) goes through the exact same OTP
    # confirmation as a password registration — proving identity to Google/
    # Apple is not proof of owning this phone number, so it gets no free
    # pass here. An existing SocialAccount linking on a later login is a
    # different path (SocialLoginView) that never touches this flag at all.
    is_phone_verified = models.BooleanField(default=False)
    # Set (alongside is_active=False) by apps.users.services.delete_account —
    # distinguishes a permanent, irreversible deletion from an ordinary
    # deactivation (which also sets is_active=False but is meant to be
    # manually reversible, see AccountDeactivateView). Never cleared once
    # set; there is no reactivation path for a deleted account. Indexed for
    # the same reason is_active-adjacent flags elsewhere in this model are —
    # a future admin/support filter on it is the expected use.
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Audit trail for the explicit written consent Azerbaijan's Law on
    # Personal Data (No. 998-IIIQ) requires specifically for special-category
    # data (health data is one) — a checkbox the mobile app merely disables
    # submission on isn't provable after the fact; this timestamp is. Set
    # once at registration (RegisterSerializer), never cleared afterward —
    # including by account deletion (apps.users.services.delete_account):
    # this timestamp is a compliance record of consent *given*, not personal
    # data about who gave it, and is deliberately left alone by the same
    # reasoning as the docstring above.
    privacy_consent_accepted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    USERNAME_FIELD = 'phone'
    REQUIRED_FIELDS = []

    objects = UserManager()

    def __str__(self):
        return self.phone or str(self.id)


class DoctorProfile(models.Model):
    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._original_is_verified = instance.is_verified
        return instance

    SPECIALIZATION_CHOICES = [
        ('general_practice', 'General Practice'),
        ('cardiology', 'Cardiology'),
        ('dermatology', 'Dermatology'),
        ('neurology', 'Neurology'),
        ('orthopedics', 'Orthopedics'),
        ('pediatrics', 'Pediatrics'),
        ('psychiatry', 'Psychiatry'),
        ('gynecology', 'Gynecology'),
        ('urology', 'Urology'),
        ('ophthalmology', 'Ophthalmology'),
        ('ent', 'ENT (Ear, Nose & Throat)'),
        ('oncology', 'Oncology'),
        ('endocrinology', 'Endocrinology'),
        ('gastroenterology', 'Gastroenterology'),
        ('pulmonology', 'Pulmonology'),
        ('radiology', 'Radiology'),
        ('anesthesiology', 'Anesthesiology'),
        ('emergency_medicine', 'Emergency Medicine'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='doctor_profile')
    # Indexed: exact-match filtered on doctor search.
    specialization = models.CharField(
        max_length=50,
        choices=SPECIALIZATION_CHOICES,
        default='general_practice',
        blank=True,
        db_index=True,
    )
    license_number = models.CharField(max_length=100, blank=True)
    bio = models.TextField(blank=True)
    diploma_file = models.FileField(
        upload_to='diplomas/', null=True, blank=True, storage=diploma_storage
    )
    # Indexed: filtered on nearly every doctor-facing search/booking query.
    is_verified = models.BooleanField(default=False, db_index=True)
    onboarding_step = models.PositiveIntegerField(default=1)
    onboarding_complete = models.BooleanField(default=False)
    slot_duration_min = models.PositiveIntegerField(default=30)
    consultation_fee = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
    )
    # Hours before an appointment within which the patient can no longer cancel
    # or self-reschedule. Drives can_cancel/can_reschedule in the API.
    cancellation_window_hours = models.PositiveIntegerField(default=2)

    def __str__(self):
        return f'Dr. {self.user.phone}'


class PatientProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='patient_profile')
    date_of_birth = models.DateField(null=True, blank=True)
    blood_type = models.CharField(max_length=5, blank=True)
    address = models.TextField(blank=True)
    # Canonical key into apps.core.i18n.locations.json, not free text.
    city = models.CharField(max_length=64, choices=CITY_CHOICES, blank=True)
    region = models.CharField(max_length=64, blank=True)
    allergies = models.TextField(blank=True)
    chronic_conditions = models.TextField(blank=True)
    medications = models.TextField(blank=True)

    def __str__(self):
        return f'Patient: {self.user.phone}'


class SocialAccount(models.Model):
    PROVIDER_GOOGLE = 'google'
    PROVIDER_APPLE = 'apple'
    PROVIDER_CHOICES = [
        (PROVIDER_GOOGLE, 'Google'),
        (PROVIDER_APPLE, 'Apple'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='social_accounts')
    provider = models.CharField(max_length=10, choices=PROVIDER_CHOICES)
    provider_uid = models.CharField(max_length=255)
    email = models.EmailField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('provider', 'provider_uid')

    def __str__(self):
        return f'{self.provider}:{self.user.phone}'


class UserDevice(models.Model):
    PLATFORM_IOS = 'ios'
    PLATFORM_ANDROID = 'android'
    PLATFORM_CHOICES = [
        (PLATFORM_IOS, 'iOS'),
        (PLATFORM_ANDROID, 'Android'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='devices')
    device_id = models.CharField(max_length=255)
    device_name = models.CharField(max_length=255, blank=True)
    platform = models.CharField(max_length=10, choices=PLATFORM_CHOICES, blank=True)
    # jti of the most recent refresh token issued to this device — lets us
    # blacklist exactly this device's session via the token_blacklist app.
    jti = models.CharField(max_length=64, blank=True)
    # jti this device's token was rotated away from, if any. Lets refresh-
    # token-reuse detection (apps/users/views.py::_detect_refresh_reuse)
    # confirm a presented, already-blacklisted jti was specifically
    # rotated-away-from-legitimately (real reuse/theft) rather than
    # blacklisted for an unrelated reason (e.g. explicit device revocation),
    # which would otherwise look identical from blacklist state alone.
    previous_jti = models.CharField(max_length=64, blank=True, db_index=True)
    last_seen_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'device_id')
        ordering = ['-last_seen_at']

    def __str__(self):
        return f'{self.user.phone} — {self.device_name or self.device_id}'


class PasswordResetOTP(models.Model):
    # Number of wrong-code guesses after which the OTP is retired, forcing the
    # user to request a fresh code. Caps per-account brute force independently
    # of the per-IP throttle.
    MAX_ATTEMPTS = 5

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_reset_otps')
    code_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'used', 'expires_at']),
        ]


class PhoneVerificationOTP(models.Model):
    """Same shape as PasswordResetOTP/PhoneChangeRequest — see those for the
    reasoning. Issued at registration (RegisterSerializer.create) for every
    new phone/password account and consumed by PhoneVerifyConfirmView to
    flip User.is_phone_verified. Renamed from EmailVerificationOTP as part
    of the phone+OTP auth migration — no field changes, only the channel
    (SMS instead of email) and the flag it flips changed."""

    MAX_ATTEMPTS = 5

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='phone_verification_otps')
    code_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'used', 'expires_at']),
        ]


class PhoneChangeRequest(models.Model):
    # Number of wrong-code guesses after which the request is retired, forcing
    # the user to request a fresh code. Caps per-account brute force
    # independently of the per-user throttle. Renamed from
    # EmailChangeRequest (new_email -> new_phone) as part of the phone+OTP
    # auth migration.
    MAX_ATTEMPTS = 5

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='phone_change_requests')
    new_phone = models.CharField(max_length=20)
    code_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'used', 'expires_at']),
        ]


@receiver(post_save, sender=User)
def create_role_profile(sender, instance, created, **kwargs):
    if not created:
        return
    if instance.role == User.ROLE_DOCTOR:
        DoctorProfile.objects.create(user=instance)
    elif instance.role == User.ROLE_PATIENT:
        PatientProfile.objects.create(user=instance)
    elif instance.role == User.ROLE_HOSPITAL:
        # Deliberately no profile created here, unlike the two branches
        # above. A hospital account's "profile" IS a apps.hospitals.models.
        # Hospital row (claimed or newly created), which needs registration-
        # time input (an existing hospital_id to claim, or a name+city to
        # create) that this zero-argument signal has no way to supply.
        # apps.users.serializers.RegisterSerializer.create() calls
        # apps.hospitals.services.claim_or_create_hospital() explicitly,
        # inside the same transaction as this User row, right after this
        # signal fires. Do not "fix" this branch by adding a bare
        # HospitalProfile.objects.create(user=instance) call — there is no
        # such model; the registry entry IS the profile (see apps.hospitals.
        # models.Hospital's docstring).
        pass


def cancel_future_appointments_for_doctor(doctor):
    """Auto-cancel this doctor's future pending/confirmed appointments and
    notify the affected patients. Called whenever a doctor becomes unbookable
    (deactivated or loses verification) so patients aren't left holding a
    booking nobody can act on. Reuses the existing booking-cancelled
    notification path rather than a bespoke message.

    Never the patient's fault — always a full refund for any appointment
    here that was actually paid for (see
    apps.payments.service.refund_appointment_payment, a no-op when nothing
    was ever paid). That call never raises, so a refund API failure can't
    abort this loop or the User.save() that triggered it, for the other
    appointments still to be cancelled/notified."""
    from django.core.cache import cache
    from django.utils import timezone
    from apps.appointments.models import Appointment

    appointments = list(
        Appointment.objects.filter(
            doctor=doctor,
            status__in=[
                Appointment.STATUS_PENDING,
                Appointment.STATUS_CONFIRMED,
                Appointment.STATUS_REQUIRES_RESCHEDULING,
            ],
            starts_at__gt=timezone.now(),
        )
    )
    if not appointments:
        return

    Appointment.objects.filter(pk__in=[a.pk for a in appointments]).update(
        status=Appointment.STATUS_CANCELLED, updated_at=timezone.now()
    )

    from apps.notifications.tasks import send_booking_cancelled
    from apps.payments.service import refund_appointment_payment
    for appt in appointments:
        cache.delete(f'slots:{appt.doctor_id}:{appt.workplace_id}:{timezone.localdate(appt.starts_at)}')
        refund_appointment_payment(appt, reason='doctor_deactivated')
        try:
            send_booking_cancelled.delay(str(appt.id))
        except Exception:
            logger.exception(
                'Failed to enqueue cancellation notification for appointment %s', appt.id
            )


def cancel_future_appointments_for_patient(patient):
    """Patient-side mirror of cancel_future_appointments_for_doctor: same
    shape, same refund-unconditionally reasoning, same no-op-when-nothing-
    to-do short-circuit — the only difference is which side of the booking
    is filtered on and which cancellation `reason` is recorded on the
    refund. Notifies the treating doctor instead of the patient (see
    apps.notifications.tasks.send_booking_cancelled, which already looks up
    both sides of the appointment rather than hardcoding a recipient).

    Unlike the doctor version, there is no post_save signal wired to this
    one — deactivating a *patient* account has never cancelled their
    bookings (only a doctor becoming unbookable does that automatically),
    and that stays true for AccountDeactivateView. This function has
    exactly one caller: apps.users.services.delete_account, for the
    patient-initiated permanent-deletion path, where leaving future
    bookings dangling for a patient who no longer exists would strand the
    doctor with an appointment nobody can attend or act on.
    """
    from django.core.cache import cache
    from django.utils import timezone
    from apps.appointments.models import Appointment

    appointments = list(
        Appointment.objects.filter(
            patient=patient,
            status__in=[
                Appointment.STATUS_PENDING,
                Appointment.STATUS_CONFIRMED,
                Appointment.STATUS_REQUIRES_RESCHEDULING,
            ],
            starts_at__gt=timezone.now(),
        )
    )
    if not appointments:
        return

    Appointment.objects.filter(pk__in=[a.pk for a in appointments]).update(
        status=Appointment.STATUS_CANCELLED, updated_at=timezone.now()
    )

    from apps.notifications.tasks import send_booking_cancelled
    from apps.payments.service import refund_appointment_payment
    for appt in appointments:
        cache.delete(f'slots:{appt.doctor_id}:{appt.workplace_id}:{timezone.localdate(appt.starts_at)}')
        refund_appointment_payment(appt, reason='patient_account_deleted')
        try:
            send_booking_cancelled.delay(str(appt.id))
        except Exception:
            logger.exception(
                'Failed to enqueue cancellation notification for appointment %s', appt.id
            )


@receiver(post_save, sender=User)
def cancel_appointments_on_deactivation(sender, instance, created, **kwargs):
    if created or instance.role != User.ROLE_DOCTOR:
        return
    original = getattr(instance, '_original_is_active', None)
    if original is True and instance.is_active is False:
        cancel_future_appointments_for_doctor(instance)


@receiver(post_save, sender=DoctorProfile)
def notify_doctor_verified(sender, instance, created, **kwargs):
    if created:
        return
    original = getattr(instance, '_original_is_verified', None)
    if original is False and instance.is_verified is True:
        try:
            from apps.notifications.tasks import send_doctor_verified
            send_doctor_verified.delay(instance.user_id)
        except Exception:
            logger.exception('Failed to dispatch verification notification for doctor %s', instance.user_id)
    elif original is True and instance.is_verified is False:
        # A credential edit (apps.doctors.serializers.
        # DoctorProfileWriteSerializer.update / apps.doctors.views.
        # DiplomaUploadView) also flips is_verified False through this same
        # signal, but it isn't a trust/safety action the way an admin
        # unverify (apps.users.admin.DoctorProfileAdmin.unverify_doctors) is
        # — the doctor edited their own profile, nobody flagged a problem.
        # Cancelling appointments a patient booked in good faith while the
        # prior credentials were genuinely reviewed would do real harm
        # (surprise cancellation + refund/rebook) for what might be a one-
        # character license-number typo fix. New bookings are already
        # blocked until re-review (is_verified gates doctor search/booking
        # everywhere), so that's sufficient — only an actual admin unverify
        # cascades into cancelling existing appointments. Those callers set
        # this transient attribute before saving to opt out; do not add it
        # anywhere else without the same reasoning.
        if not getattr(instance, '_verification_reset_skip_cascade', False):
            cancel_future_appointments_for_doctor(instance.user)

import datetime
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from apps.core.i18n import city_label, region_label
from apps.core.i18n.errors import err
from apps.doctors.models import BlockedPeriod, WorkingHours, Workplace
from apps.family.serializers import DependentBriefSerializer
from apps.family.services import resolve_dependent
from apps.subscriptions.entitlements import entitled_doctor_filter, is_promoted, limits_for
from apps.users.i18n import specialization_label, viewer_language
from .models import (
    Appointment, AppointmentDispute, CANCELLATION_WINDOW_HOURS, REVIEW_EDIT_WINDOW_DAYS, Review,
    ReviewReport,
)

User = get_user_model()


class DoctorBriefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()
    specialization = serializers.SerializerMethodField()
    specialization_display = serializers.SerializerMethodField()

    def get_specialization(self, obj):
        try:
            return obj.doctor_profile.specialization
        except Exception:
            return ''

    def get_specialization_display(self, obj):
        try:
            return specialization_label(
                obj.doctor_profile.specialization, viewer_language(self.context)
            )
        except Exception:
            return ''


class PatientBriefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()


class WorkplaceBriefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    address = serializers.CharField()
    city = serializers.CharField()
    city_display = serializers.SerializerMethodField()
    region = serializers.CharField()
    region_display = serializers.SerializerMethodField()

    def get_city_display(self, obj):
        return city_label(obj.city, viewer_language(self.context))

    def get_region_display(self, obj):
        return region_label(obj.region, viewer_language(self.context)) if obj.region else ''


class AppointmentSerializer(serializers.ModelSerializer):
    """`patient` is always the account owner — the authorized `User` who
    booked, is billed, and receives notifications for this appointment; that
    never changes. `dependent`, when not null, is the actual clinical
    subject of the visit — a managed family member, not the account owner.
    Both are exposed explicitly and unambiguously so a doctor-facing client
    never renders `patient`'s name as "who this visit is for" when a
    `dependent` is set — that would be a patient-safety issue, not just a
    cosmetic one."""

    doctor = DoctorBriefSerializer(read_only=True)
    patient = PatientBriefSerializer(read_only=True)
    dependent = DependentBriefSerializer(read_only=True)
    workplace = WorkplaceBriefSerializer(read_only=True)
    # Server-computed so the client doesn't hardcode the cancellation rule.
    can_cancel = serializers.SerializerMethodField()
    can_reschedule = serializers.SerializerMethodField()
    cancellation_refund_eligible = serializers.SerializerMethodField()
    has_review = serializers.SerializerMethodField()
    review = serializers.SerializerMethodField()
    can_edit_review = serializers.SerializerMethodField()
    has_open_dispute = serializers.SerializerMethodField()
    can_mark_no_show = serializers.BooleanField(read_only=True)
    can_pay = serializers.SerializerMethodField()

    class Meta:
        model = Appointment
        fields = [
            'id', 'doctor', 'patient', 'dependent', 'workplace',
            'starts_at', 'ends_at', 'status', 'reason', 'notes', 'created_at',
            'can_cancel', 'can_reschedule', 'cancellation_refund_eligible',
            'has_review', 'review', 'can_edit_review', 'has_open_dispute',
            'can_mark_no_show', 'can_pay',
        ]

    def _beyond_window(self, obj):
        try:
            hours = obj.doctor.doctor_profile.cancellation_window_hours
        except Exception:
            hours = CANCELLATION_WINDOW_HOURS
        return obj.starts_at > timezone.now() + timedelta(hours=hours)

    def get_can_cancel(self, obj):
        # Cancellation itself is always allowed for a pending/confirmed
        # appointment, regardless of the window — see
        # PatientAppointmentDetailView.delete and the phase-1 money-handling
        # audit (a hard block here used to force the patient into leaving
        # the appointment to lapse into a doctor-marked no-show instead of
        # letting them free the slot). cancellation_refund_eligible below is
        # what actually gates the refund. REQUIRES_RESCHEDULING is included so
        # a patient who doesn't want a new time isn't stuck with the booking.
        return obj.status in (
            Appointment.STATUS_PENDING,
            Appointment.STATUS_CONFIRMED,
            Appointment.STATUS_REQUIRES_RESCHEDULING,
        )

    def get_cancellation_refund_eligible(self, obj):
        # The doctor asked to move it — never the patient's fault, so always
        # a full refund regardless of the window.
        if obj.status == Appointment.STATUS_REQUIRES_RESCHEDULING:
            return True
        return (
            obj.status in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED)
            and self._beyond_window(obj)
        )

    def get_can_pay(self, obj):
        # Whether a checkout may be opened, not whether one is still owed —
        # the client already knows the payment itself. Lets the app offer
        # payment when creating it right after booking failed.
        from apps.payments.service import payments_enabled
        profile = getattr(obj.doctor, 'doctor_profile', None)
        return (
            obj.status in (
                Appointment.STATUS_PENDING,
                Appointment.STATUS_CONFIRMED,
                Appointment.STATUS_REQUIRES_RESCHEDULING,
            )
            and payments_enabled()
            and (getattr(profile, 'consultation_fee', None) or 0) > 0
        )

    def get_can_reschedule(self, obj):
        # The doctor explicitly asked for a new time → always reschedulable.
        if obj.status == Appointment.STATUS_REQUIRES_RESCHEDULING:
            return True
        return (
            obj.status in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED)
            and self._beyond_window(obj)
        )

    def get_has_review(self, obj):
        try:
            return obj.review is not None
        except Exception:
            return False

    def get_review(self, obj):
        # Nested so the client reads its own review together with the
        # appointment instead of needing a separate GET round-trip.
        try:
            return ReviewSerializer(obj.review).data
        except Review.DoesNotExist:
            return None

    def get_can_edit_review(self, obj):
        # Server-computed so the client doesn't hardcode the edit-window rule.
        try:
            review = obj.review
        except Review.DoesNotExist:
            return False
        return timezone.now() - review.created_at <= timedelta(days=REVIEW_EDIT_WINDOW_DAYS)

    def get_has_open_dispute(self, obj):
        # Reuses the prefetched, already-status-filtered list set by
        # _with_appointment_list_prefetches (views.py) when present — a
        # plain .filter() on a reverse manager always bypasses the
        # prefetch_related cache, so that view builds this to_attr instead.
        # Falls back to a direct query for the single-object views that
        # don't need the prefetch (one appointment, not a list — no N+1).
        prefetched = getattr(obj, 'prefetched_open_disputes', None)
        if prefetched is not None:
            return bool(prefetched)
        return obj.disputes.filter(status=AppointmentDispute.STATUS_OPEN).exists()


class BookingSerializer(serializers.Serializer):
    doctor_id = serializers.UUIDField()
    workplace_id = serializers.UUIDField()
    starts_at = serializers.DateTimeField()
    reason = serializers.CharField(allow_blank=True, default='')
    # Optional: books this appointment for one of the patient's managed
    # family members instead of the patient themself. Resolved to the actual
    # Dependent instance by validate_dependent_id, or None if omitted.
    dependent_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_starts_at(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError(err('appointments.must_be_future', self.context))
        return value

    def validate_dependent_id(self, value):
        return resolve_dependent(self.context['request'].user, value, self.context)

    def validate(self, attrs):
        try:
            doctor = User.objects.select_related('doctor_profile', 'subscription').get(
                pk=attrs['doctor_id'], role='doctor', is_active=True, doctor_profile__is_verified=True,
                **entitled_doctor_filter(),
            )
        except User.DoesNotExist:
            raise serializers.ValidationError({'doctor_id': err('doctors.not_found', self.context)})

        try:
            workplace = Workplace.objects.get(pk=attrs['workplace_id'], doctor=doctor)
        except Workplace.DoesNotExist:
            raise serializers.ValidationError(
                {'workplace_id': err('appointments.workplace_not_found', self.context)}
            )

        try:
            slot_duration = doctor.doctor_profile.slot_duration_min
        except Exception:
            slot_duration = 30

        starts_at = attrs['starts_at']
        ends_at = starts_at + timedelta(minutes=slot_duration)

        # Validate against the doctor's working hours for this weekday/workplace.
        local_starts = timezone.localtime(starts_at)
        weekday = local_starts.weekday()
        try:
            wh = WorkingHours.objects.get(workplace=workplace, weekday=weekday, is_active=True)
        except WorkingHours.DoesNotExist:
            raise serializers.ValidationError(
                {'starts_at': err('appointments.doctor_not_working_this_day', self.context)}
            )
        day_start = timezone.make_aware(
            datetime.datetime.combine(local_starts.date(), wh.start_time)
        )
        day_end = timezone.make_aware(
            datetime.datetime.combine(local_starts.date(), wh.end_time)
        )
        if not (day_start <= starts_at and ends_at <= day_end):
            raise serializers.ValidationError(
                {'starts_at': err('appointments.outside_working_hours', self.context)}
            )

        # Require the start to land on the doctor's slot grid so clients can't
        # book off-grid times (e.g. 09:07) that straddle two published slots.
        offset_minutes = (starts_at - day_start).total_seconds() / 60
        if offset_minutes < 0 or offset_minutes % slot_duration != 0:
            raise serializers.ValidationError(
                {'starts_at': err('appointments.invalid_slot', self.context)}
            )

        # Validate against blocked periods.
        if BlockedPeriod.objects.filter(
            doctor=doctor,
            starts_at__lt=ends_at,
            ends_at__gt=starts_at,
        ).filter(Q(workplace=workplace) | Q(workplace__isnull=True)).exists():
            raise serializers.ValidationError(
                {'starts_at': err('appointments.slot_unavailable', self.context)}
            )

        overlap = Appointment.objects.filter(
            doctor=doctor,
            starts_at__lt=ends_at,
            ends_at__gt=starts_at,
        ).exclude(status__in=[Appointment.STATUS_CANCELLED, Appointment.STATUS_DECLINED])

        if overlap.exists():
            raise serializers.ValidationError(
                {'starts_at': err('appointments.slot_taken', self.context)}
            )

        # Monthly booking cap (Başlanğıc tier only — see
        # apps.subscriptions.plans.PLAN_LIMITS['appointments_per_month']).
        # Deliberately reuses the exact overlap-slot wording above rather
        # than a distinct error: the patient has no reason to learn a
        # doctor's billing state, only that this particular booking can't
        # go through.
        monthly_cap = limits_for(doctor)['appointments_per_month']
        if monthly_cap is not None:
            local_start = timezone.localtime(starts_at)
            month_start = local_start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            next_month_start = (month_start + timedelta(days=32)).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0,
            )
            booked_this_month = Appointment.objects.filter(
                doctor=doctor, starts_at__gte=month_start, starts_at__lt=next_month_start,
            ).exclude(status__in=[Appointment.STATUS_CANCELLED, Appointment.STATUS_DECLINED]).count()
            if booked_this_month >= monthly_cap:
                raise serializers.ValidationError(
                    {'starts_at': err('appointments.slot_taken', self.context)}
                )

        attrs['_doctor'] = doctor
        attrs['_workplace'] = workplace
        attrs['_ends_at'] = ends_at
        return attrs

    def create(self, validated_data):
        return Appointment.objects.create(
            doctor=validated_data['_doctor'],
            patient=self.context['request'].user,
            dependent=validated_data.get('dependent_id'),
            workplace=validated_data['_workplace'],
            starts_at=validated_data['starts_at'],
            ends_at=validated_data['_ends_at'],
            reason=validated_data.get('reason', ''),
        )


class AppointmentStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=[
        Appointment.STATUS_CONFIRMED,
        Appointment.STATUS_DECLINED,
        Appointment.STATUS_CANCELLED,
        Appointment.STATUS_COMPLETED,
        Appointment.STATUS_REQUIRES_RESCHEDULING,
        Appointment.STATUS_NO_SHOW,
    ])


class DoctorNotesSerializer(serializers.Serializer):
    notes = serializers.CharField(allow_blank=True)


class RescheduleSerializer(serializers.Serializer):
    starts_at = serializers.DateTimeField()

    def validate_starts_at(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError(err('appointments.reschedule_must_be_future', self.context))
        return value


class AppointmentDisputeSerializer(serializers.ModelSerializer):
    class Meta:
        model = AppointmentDispute
        fields = ['id', 'appointment', 'reason', 'status', 'created_at', 'resolved_at']
        read_only_fields = ['id', 'appointment', 'status', 'created_at', 'resolved_at']


class ReviewSerializer(serializers.ModelSerializer):
    patient_name = serializers.SerializerMethodField()

    class Meta:
        model = Review
        fields = ['id', 'appointment', 'rating', 'comment', 'patient_name', 'created_at', 'updated_at']
        read_only_fields = ['id', 'appointment', 'patient_name', 'created_at', 'updated_at']

    def get_patient_name(self, obj):
        # patient is null after apps.users.services.delete_account has
        # anonymized this review (see Review.patient's docstring) — the
        # mobile ReviewModel already falls back to a generic "Patient"
        # label when this is blank.
        if obj.patient is None:
            return ''
        # No email/phone fallback here (unlike the internal display-name
        # helpers elsewhere) — this is a public-facing label on a doctor's
        # review, and first/last name is a required registration field, so
        # falling through to contact info would only ever leak PII for
        # pre-migration edge cases, never provide a meaningfully better label.
        return f'{obj.patient.first_name} {obj.patient.last_name}'.strip()


class ReviewReportSerializer(serializers.ModelSerializer):
    details = serializers.CharField(allow_blank=True, max_length=2000, required=False)

    class Meta:
        model = ReviewReport
        fields = ['id', 'review', 'reason', 'details', 'created_at']
        read_only_fields = ['id', 'review', 'created_at']


class ReviewCreateSerializer(serializers.Serializer):
    rating = serializers.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = serializers.CharField(allow_blank=True, default='')

    def validate(self, attrs):
        appointment = self.context['appointment']
        if appointment.status != Appointment.STATUS_COMPLETED:
            raise serializers.ValidationError(err('appointments.review_requires_completed', self.context))
        if appointment.patient != self.context['request'].user:
            raise serializers.ValidationError(err('appointments.review_not_own', self.context))
        # hasattr on a OneToOne reverse accessor is unreliable because
        # RelatedObjectDoesNotExist may or may not subclass AttributeError
        # depending on the Django version. Use explicit try/except instead.
        try:
            appointment.review  # type: ignore[attr-defined]
            raise serializers.ValidationError(err('appointments.review_already_exists', self.context))
        except Review.DoesNotExist:
            pass
        return attrs

    def create(self, validated_data):
        appointment = self.context['appointment']

        # Anti-fraud signal: a doctor gaming their own rating via patient
        # accounts they control would have no genuine message history with
        # those "patients" before the booking existed. Real patient/doctor
        # contact predating the appointment (a message either side sent
        # before starts_at) is treated as evidence against that; its
        # absence doesn't block the review, only flags it for manual
        # admin review. Lazy import — apps.messaging isn't a dependency of
        # apps.appointments anywhere else, and importing it at module level
        # here would risk a circular import against apps.messaging.views
        # (which imports apps.appointments.models.Appointment).
        from apps.messaging.models import Message
        had_prior_contact = Message.objects.filter(
            thread__patient=appointment.patient,
            thread__doctor=appointment.doctor,
            created_at__lt=appointment.starts_at,
        ).exists()

        return Review.objects.create(
            appointment=appointment,
            doctor=appointment.doctor,
            patient=appointment.patient,
            rating=validated_data['rating'],
            comment=validated_data.get('comment', ''),
            needs_manual_review=not had_prior_contact,
        )


class ReviewUpdateSerializer(serializers.Serializer):
    rating = serializers.IntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = serializers.CharField(allow_blank=True, default='')

    def validate(self, attrs):
        review = self.context['review']
        # Redundant with the view's patient-scoped lookup, but kept as a
        # defensive check in line with the rest of the project.
        if review.patient != self.context['request'].user:
            raise serializers.ValidationError(err('appointments.review_edit_not_own', self.context))
        if timezone.now() - review.created_at > timedelta(days=REVIEW_EDIT_WINDOW_DAYS):
            raise serializers.ValidationError(err('appointments.review_edit_window_expired', self.context))
        return attrs


class DoctorPublicSerializer(serializers.ModelSerializer):
    specialization = serializers.SerializerMethodField()
    specialization_display = serializers.SerializerMethodField()
    slot_duration_min = serializers.SerializerMethodField()
    primary_workplace = serializers.SerializerMethodField()
    average_rating = serializers.SerializerMethodField()
    review_count = serializers.SerializerMethodField()
    consultation_fee = serializers.SerializerMethodField()
    avatar_url = serializers.SerializerMethodField()
    next_slot_at = serializers.SerializerMethodField()
    distance_km = serializers.SerializerMethodField()
    is_promoted = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'first_name', 'last_name',
            'specialization', 'specialization_display',
            'slot_duration_min', 'consultation_fee', 'primary_workplace',
            'average_rating', 'review_count', 'avatar_url',
            'next_slot_at', 'distance_km', 'is_promoted',
        ]

    def get_specialization(self, obj):
        try:
            return obj.doctor_profile.specialization
        except Exception:
            return ''

    def get_specialization_display(self, obj):
        try:
            return specialization_label(
                obj.doctor_profile.specialization, viewer_language(self.context)
            )
        except Exception:
            return ''

    def get_slot_duration_min(self, obj):
        try:
            return obj.doctor_profile.slot_duration_min
        except Exception:
            return 30

    def get_primary_workplace(self, obj):
        # obj.workplaces.all() reuses the prefetch_related('workplaces') cache
        # from the queryset (DoctorListView/FavoriteListCreateView) — filtering
        # via .filter()/.first() instead would issue a fresh query per doctor,
        # defeating the prefetch and reintroducing N+1.
        workplaces = list(obj.workplaces.all())
        if not workplaces:
            return None
        wp = next((w for w in workplaces if w.is_primary), workplaces[0])
        lang = viewer_language(self.context)
        return {
            'id': str(wp.id),
            'name': wp.name,
            'address': wp.address,
            'city': wp.city,
            'city_display': city_label(wp.city, lang),
            'region': wp.region,
            'region_display': region_label(wp.region, lang) if wp.region else '',
        }

    def get_average_rating(self, obj):
        if hasattr(obj, 'avg_rating'):
            result = obj.avg_rating
            return round(result, 1) if result is not None else None
        from django.db.models import Avg
        result = obj.doctor_reviews.aggregate(avg=Avg('rating'))['avg']
        return round(result, 1) if result is not None else None

    def get_review_count(self, obj):
        if hasattr(obj, 'total_reviews'):
            return obj.total_reviews
        return obj.doctor_reviews.count()

    def get_consultation_fee(self, obj):
        try:
            fee = obj.doctor_profile.consultation_fee
            return str(fee) if fee is not None else None
        except Exception:
            return None

    def get_avatar_url(self, obj):
        if not obj.avatar:
            return None
        url = obj.avatar.url
        request = self.context.get('request')
        if request and not url.startswith(('http://', 'https://')):
            url = request.build_absolute_uri(url)
        return url

    def get_next_slot_at(self, obj):
        # Only populated by DoctorListView for ordering=next_slot.
        value = getattr(obj, 'next_slot_at', None)
        return value.isoformat() if value else None

    def get_distance_km(self, obj):
        # Only annotated when lat/lng were sent with the request.
        value = getattr(obj, 'distance_km', None)
        return round(float(value), 1) if value is not None else None

    def get_is_promoted(self, obj):
        return is_promoted(obj)


class DoctorDetailSerializer(DoctorPublicSerializer):
    bio = serializers.SerializerMethodField()
    workplaces = serializers.SerializerMethodField()

    class Meta(DoctorPublicSerializer.Meta):
        fields = DoctorPublicSerializer.Meta.fields + ['bio', 'workplaces']

    def get_bio(self, obj):
        try:
            return obj.doctor_profile.bio
        except Exception:
            return ''

    def get_workplaces(self, obj):
        from apps.doctors.serializers import WorkplaceSerializer
        return WorkplaceSerializer(
            obj.workplaces.prefetch_related('working_hours'), many=True, context=self.context
        ).data


class DoctorShareSerializer(DoctorDetailSerializer):
    """Anonymous share-link/QR-code preview (see PublicDoctorDetailView).
    Reuses DoctorDetailSerializer's field logic but drops consultation_fee,
    next_slot_at, distance_km and is_promoted — booking/ranking details that
    don't belong in a link a stranger without an app session can open."""

    class Meta(DoctorDetailSerializer.Meta):
        fields = [
            'id', 'first_name', 'last_name', 'specialization', 'specialization_display',
            'avatar_url', 'bio', 'primary_workplace', 'average_rating', 'review_count', 'workplaces',
        ]


class DoctorRosterSerializer(DoctorShareSerializer):
    """One row of a hospital's public doctor roster (see
    PublicHospitalDoctorsView) — trims DoctorShareSerializer further still:
    bio/workplaces would just repeat the hospital the caller already knows
    it's looking at."""

    class Meta(DoctorShareSerializer.Meta):
        fields = [
            'id', 'first_name', 'last_name', 'specialization', 'specialization_display',
            'avatar_url', 'average_rating', 'review_count',
        ]

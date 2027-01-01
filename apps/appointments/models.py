import datetime
import logging
import uuid

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Func, Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

logger = logging.getLogger(__name__)

# Hours before an appointment within which the patient can no longer cancel or
# self-reschedule it. Single source of truth for the serializer (can_cancel /
# can_reschedule flags the client reads) and the cancel/reschedule views.
CANCELLATION_WINDOW_HOURS = 2

# Days after a review is created during which the patient may still edit it.
# Single source of truth for the serializer (can_edit_review flag the client
# reads) and the review update view. Deletion is not time-limited.
REVIEW_EDIT_WINDOW_DAYS = 7

# Visits auto-complete within ~30 minutes of ending (see
# apps.notifications.tasks.auto_complete_past_appointments), so a doctor needs
# a way to correct that to a no-show afterwards.
NO_SHOW_CORRECTION_HOURS = 24


class Appointment(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_DECLINED = 'declined'
    STATUS_CANCELLED = 'cancelled'
    STATUS_COMPLETED = 'completed'
    STATUS_REQUIRES_RESCHEDULING = 'requires_rescheduling'
    STATUS_NO_SHOW = 'no_show'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_CONFIRMED, 'Confirmed'),
        (STATUS_DECLINED, 'Declined'),
        (STATUS_CANCELLED, 'Cancelled'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_REQUIRES_RESCHEDULING, 'Requires Rescheduling'),
        (STATUS_NO_SHOW, 'No-show'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    doctor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='doctor_appointments',
    )
    patient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='patient_appointments',
    )
    # Optional: which of the account owner's managed family members this
    # visit is actually for. `patient` above is unchanged and remains the
    # account owner (contact/payer/notification target) in every case —
    # `dependent`, when set, is the real clinical subject of the visit. Added
    # in a follow-up migration once apps.family exists, to avoid a circular
    # app dependency at apps.appointments' initial migration (same reasoning
    # as apps.medications.Medication.prescription_item).
    dependent = models.ForeignKey(
        'family.Dependent',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='appointments',
    )
    workplace = models.ForeignKey(
        'doctors.Workplace',
        on_delete=models.PROTECT,
        related_name='appointments',
    )
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_PENDING)
    # Set when a doctor cancels a CONFIRMED appointment (via
    # DoctorAppointmentStatusView) inside cancellation_window_hours of its
    # start. An accountability/stats signal only (see DoctorStatsView and
    # AppointmentAdmin) — it never blocks the cancellation itself, and it
    # has no bearing on the refund: a doctor-initiated cancellation always
    # refunds the patient in full regardless of timing (see
    # apps.payments.service.refund_appointment_payment). This flag exists
    # purely to make late doctor-initiated cancellations visible/countable.
    doctor_cancelled_late = models.BooleanField(default=False)

    def clean(self):
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValidationError({'ends_at': 'End time must be after start time.'})
    reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['doctor', 'starts_at']),
            models.Index(fields=['patient', 'status']),
            models.Index(fields=['status', 'ends_at'], name='appt_status_ends_idx'),
        ]
        ordering = ['-starts_at']
        constraints = [
            # Database-level guarantee against double-booking: two active
            # (non-cancelled/declined) appointments for the same doctor may not
            # have overlapping [starts_at, ends_at) ranges. Backstops the
            # application-level row lock in the booking/reschedule views and
            # closes the READ COMMITTED phantom-insert race. Requires the
            # btree_gist extension (added in the accompanying migration).
            ExclusionConstraint(
                name='appt_no_overlap_per_doctor',
                expressions=[
                    ('doctor', RangeOperators.EQUAL),
                    (
                        Func(
                            F('starts_at'),
                            F('ends_at'),
                            function='TSTZRANGE',
                            output_field=DateTimeRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=~Q(status__in=['cancelled', 'declined']),
            ),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._original_status = instance.status
        return instance

    @property
    def can_mark_no_show(self):
        """A started CONFIRMED visit, or a COMPLETED one within
        NO_SHOW_CORRECTION_HOURS of its end — unless a prescription or review
        already shows the patient was there."""
        now = timezone.now()
        if self.status == self.STATUS_CONFIRMED:
            return self.starts_at <= now
        if self.status != self.STATUS_COMPLETED:
            return False
        if now > self.ends_at + datetime.timedelta(hours=NO_SHOW_CORRECTION_HOURS):
            return False
        # hasattr is safe here: Django's RelatedObjectDoesNotExist subclasses
        # AttributeError.
        return not hasattr(self, 'prescription') and not hasattr(self, 'review')

    def __str__(self):
        return f'{self.patient} → Dr.{self.doctor} @ {self.starts_at:%Y-%m-%d %H:%M}'


def has_shared_appointment_history(patient, doctor):
    """True once `doctor` and `patient` have at least one appointment
    between them that didn't end up cancelled/declined — a single
    never-happened appointment shouldn't unlock anything permanent. This is
    the shared "real relationship" bar: originally written for gating a new
    messaging thread (apps.messaging.views.ThreadListCreateView) and reused
    here so a doctor viewing a patient's clinical profile/records
    (apps.records.views) is held to the exact same rule — one relationship
    definition, not two that can quietly drift apart."""
    return Appointment.objects.filter(patient=patient, doctor=doctor).exclude(
        status__in=[Appointment.STATUS_CANCELLED, Appointment.STATUS_DECLINED]
    ).exists()


@receiver(post_save, sender='appointments.Appointment')
def notify_waitlist_on_cancellation(sender, instance, created, **kwargs):
    if created:
        return
    original = getattr(instance, '_original_status', None)
    freed = {Appointment.STATUS_CANCELLED, Appointment.STATUS_DECLINED}
    if original not in (None, *freed) and instance.status in freed:
        try:
            from apps.notifications.tasks import notify_waitlist_slot_available
            notify_waitlist_slot_available.delay(str(instance.doctor_id))
        except Exception:
            logger.exception('Failed to dispatch waitlist notification for appointment %s', instance.pk)


class Waitlist(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    patient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='waitlist_entries',
    )
    doctor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='waitlist',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [['patient', 'doctor']]
        ordering = ['created_at']

    def __str__(self):
        return f'{self.patient} waiting for Dr.{self.doctor}'


class Favorite(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    patient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='favorites',
    )
    doctor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='favorited_by',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [['patient', 'doctor']]
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.patient} ♥ Dr.{self.doctor}'


class Review(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    appointment = models.OneToOneField(
        Appointment,
        on_delete=models.CASCADE,
        related_name='review',
    )
    doctor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='doctor_reviews',
    )
    # Nullable — not at creation (ReviewCreateSerializer always sets it) but
    # for apps.users.services.delete_account's account-deletion cascade:
    # the review itself is retained (deleting it would silently change the
    # doctor's aggregate rating), but the FK back to an identifiable
    # reviewer is explicitly nulled out rather than left in place. SET_NULL,
    # not CASCADE, to match — deleting this user's row must never delete
    # the review, only the reference to it (in practice the User row is
    # never actually deleted, only scrubbed in place, but the FK shape
    # should say what it means regardless).
    patient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='patient_reviews',
    )
    rating = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True)
    # Anti-fraud signal, not a block: set when the review is created and no
    # message thread/messages exist between this patient/doctor pair
    # predating the appointment's starts_at — i.e. no evidence of real prior
    # contact, which is what a doctor gaming their own rating via
    # self-controlled patient accounts would look like. Surfaced in Django
    # admin for manual follow-up (see ReviewCreateSerializer.create).
    needs_manual_review = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['doctor'], name='appointment_doctor__dd3270_idx'),
        ]

    def __str__(self):
        return f'{self.patient} → Dr.{self.doctor}: {self.rating}★'


class AppointmentDispute(models.Model):
    """A patient contesting a status mark on their appointment (in practice,
    almost always a no-show) for admin follow-up. Mirrors the shape of
    apps.messaging.models.Report — free-text reason, filed by POST, reviewed
    manually via Django admin. No automated action is taken: an admin who
    agrees reverts the appointment status and/or triggers a refund by hand
    (see apps.payments.service.refund_appointment_payment)."""

    STATUS_OPEN = 'open'
    STATUS_RESOLVED = 'resolved'
    STATUS_CHOICES = [
        (STATUS_OPEN, 'Open'),
        (STATUS_RESOLVED, 'Resolved'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    appointment = models.ForeignKey(Appointment, on_delete=models.CASCADE, related_name='disputes')
    filed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='appointment_disputes_filed',
    )
    reason = models.TextField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_OPEN)
    admin_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.filed_by.phone} disputed appointment {self.appointment_id} ({self.status})'


class ReviewReport(models.Model):
    """Someone flagging a published review as abusive for admin follow-up.
    Same shape and reasons as apps.messaging.models.Report: nothing happens
    automatically, an admin deletes the review by hand if the report holds.
    One per reporter and review, so repeated taps don't pile up."""

    REASON_SPAM = 'spam'
    REASON_HARASSMENT = 'harassment'
    REASON_INAPPROPRIATE = 'inappropriate_content'
    REASON_FRAUD = 'fraud'
    REASON_OTHER = 'other'
    REASON_CHOICES = [
        (REASON_SPAM, 'Spam'),
        (REASON_HARASSMENT, 'Harassment'),
        (REASON_INAPPROPRIATE, 'Inappropriate content'),
        (REASON_FRAUD, 'Fraud or scam'),
        (REASON_OTHER, 'Other'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    review = models.ForeignKey(Review, on_delete=models.CASCADE, related_name='reports')
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='review_reports_filed',
    )
    reason = models.CharField(max_length=30, choices=REASON_CHOICES)
    details = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['review', 'reporter'], name='unique_review_report_per_user'),
        ]

    def __str__(self):
        return f'{self.reporter.phone} reported review {self.review_id} ({self.reason})'

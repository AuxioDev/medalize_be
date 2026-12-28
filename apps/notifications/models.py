import datetime
import uuid

from django.conf import settings
from django.db import models


class FCMToken(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='fcm_tokens',
    )
    token = models.CharField(max_length=500, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.user.phone} — {self.token[:20]}...'


class Notification(models.Model):
    TYPE_REMINDER = 'appointment_reminder'
    TYPE_CONFIRMED = 'booking_confirmed'
    TYPE_CANCELLED = 'booking_cancelled'
    TYPE_RESCHEDULING = 'rescheduling_required'
    TYPE_GENERAL = 'general'
    TYPE_SUBSCRIPTION = 'subscription'
    TYPE_HOSPITAL = 'hospital'
    TYPE_MESSAGE = 'message'
    TYPE_CHOICES = [
        (TYPE_REMINDER, 'Appointment Reminder'),
        (TYPE_CONFIRMED, 'Booking Confirmed'),
        (TYPE_CANCELLED, 'Booking Cancelled'),
        (TYPE_RESCHEDULING, 'Rescheduling Required'),
        (TYPE_GENERAL, 'General'),
        (TYPE_SUBSCRIPTION, 'Subscription'),
        (TYPE_HOSPITAL, 'Hospital'),
        (TYPE_MESSAGE, 'Message'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    appointment = models.ForeignKey(
        'appointments.Appointment',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notifications',
    )
    type = models.CharField(max_length=50, choices=TYPE_CHOICES, default=TYPE_GENERAL)
    title = models.CharField(max_length=255)
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-sent_at']

    def __str__(self):
        return f'{self.user.phone} — {self.title}'


class NotificationPreference(models.Model):
    # Mirrors the `type` values already set on every push's `data` payload
    # (see apps.notifications.tasks — 'appointment'/'prescription' → CARE,
    # 'message' → MESSAGES, 'doctor'/'payment'/'subscription'/'hospital' →
    # ACCOUNT), so category gating in _send_push needs no new call-site
    # plumbing — see tasks.py::_CATEGORY_BY_PUSH_TYPE.
    CATEGORY_CARE = 'care'
    CATEGORY_MESSAGES = 'messages'
    CATEGORY_ACCOUNT = 'account'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notification_preference',
    )
    push_enabled = models.BooleanField(default=True)
    email_enabled = models.BooleanField(default=True)
    # Category-level push toggles — email stays governed by the single
    # email_enabled switch above (less interruptive than push by nature, and
    # every category already shares one inbox-style delivery there).
    care_push_enabled = models.BooleanField(default=True)
    messages_push_enabled = models.BooleanField(default=True)
    account_push_enabled = models.BooleanField(default=True)
    # Quiet hours suppress push only (in-app + email still deliver normally
    # — this is about not buzzing someone's phone at night, not about
    # withholding information). start > end means an overnight window (e.g.
    # 22:00-08:00); see tasks.py::_within_quiet_hours for that wraparound.
    quiet_hours_enabled = models.BooleanField(default=False)
    quiet_hours_start = models.TimeField(default=datetime.time(22, 0))
    quiet_hours_end = models.TimeField(default=datetime.time(8, 0))

    def __str__(self):
        return f'{self.user.phone} preferences'

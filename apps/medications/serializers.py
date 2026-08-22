import re

from rest_framework import serializers

from apps.core.i18n.errors import err
from apps.family.serializers import DependentBriefSerializer

from .models import DoseLog, Medication, MedicationSchedule

_TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


class MedicationScheduleSerializer(serializers.ModelSerializer):
    class Meta:
        model = MedicationSchedule
        fields = [
            'id', 'times', 'days_of_week', 'start_date', 'end_date',
            'timezone', 'is_active', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_times(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError(err('medications.times_must_be_list', self.context))
        for item in value:
            if not isinstance(item, str) or not _TIME_RE.match(item):
                raise serializers.ValidationError(
                    err('medications.invalid_time', self.context, value=item)
                )
        return value

    def validate_days_of_week(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError(err('medications.days_must_be_list', self.context))
        for item in value:
            if not isinstance(item, int) or isinstance(item, bool) or item < 0 or item > 6:
                raise serializers.ValidationError(
                    err('medications.invalid_weekday', self.context, value=item)
                )
        return value


class MedicationSerializer(serializers.ModelSerializer):
    schedules = MedicationScheduleSerializer(many=True, read_only=True)
    dependent = DependentBriefSerializer(read_only=True)

    class Meta:
        model = Medication
        fields = [
            'id', 'name', 'dosage', 'form', 'notes', 'source', 'is_active',
            'dependent', 'schedules', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'source', 'is_active', 'created_at', 'updated_at']


class MedicationScheduleUpdateSerializer(serializers.Serializer):
    """The only patient-writable action on a Medication: replacing its
    reminder schedule. A Medication's identity (name/dosage/form/notes) and
    its ``dependent`` are set once at creation time by
    PrescriptionApplyView.post — a Medication only ever exists because a
    doctor prescribed it — and never editable afterwards, so those fields
    aren't declared here and a client sending them has no effect. Providing
    ``schedules`` replaces the full set for that medication (delete +
    recreate), matching how the mobile edit screen re-submits the whole
    schedule builder at once."""

    schedules = MedicationScheduleSerializer(many=True, required=False)

    def update(self, instance, validated_data):
        if 'schedules' in validated_data:
            instance.schedules.all().delete()
            for schedule_data in validated_data['schedules']:
                MedicationSchedule.objects.create(medication=instance, **schedule_data)
        return instance


class DoseLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = DoseLog
        fields = ['id', 'schedule', 'scheduled_at', 'status', 'created_at']
        read_only_fields = ['id', 'created_at']
        # DRF auto-generates a UniqueTogetherValidator from the model's
        # UniqueConstraint(schedule, scheduled_at), which would reject a
        # repeat POST for the same dose before the view's update_or_create
        # ever runs. That constraint exists to keep the *table* free of
        # accidental duplicate rows, not to make a repeat tap/retry an
        # error — the view is deliberately idempotent instead.
        validators = []

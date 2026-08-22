from rest_framework import serializers

from apps.family.serializers import DependentBriefSerializer
from apps.family.services import resolve_dependent

from .models import MedicalRecord


class PatientClinicalSummarySerializer(serializers.Serializer):
    """Read-only clinical snapshot exposed to a doctor with an established
    appointment relationship (see apps.appointments.models.
    has_shared_appointment_history) — closes the gap where a doctor
    prescribing medication had no visibility into the patient's allergies,
    chronic conditions or current medications beyond a bare name
    (apps.appointments.serializers.PatientBriefSerializer)."""

    id = serializers.UUIDField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()
    date_of_birth = serializers.SerializerMethodField()
    blood_type = serializers.SerializerMethodField()
    allergies = serializers.SerializerMethodField()
    chronic_conditions = serializers.SerializerMethodField()
    medications = serializers.SerializerMethodField()

    def _profile(self, obj):
        return getattr(obj, 'patient_profile', None)

    def get_date_of_birth(self, obj):
        profile = self._profile(obj)
        return profile.date_of_birth if profile else None

    def get_blood_type(self, obj):
        profile = self._profile(obj)
        return profile.blood_type if profile else ''

    def get_allergies(self, obj):
        profile = self._profile(obj)
        return profile.allergies if profile else ''

    def get_chronic_conditions(self, obj):
        profile = self._profile(obj)
        return profile.chronic_conditions if profile else ''

    def get_medications(self, obj):
        profile = self._profile(obj)
        return profile.medications if profile else ''


class MedicalRecordSerializer(serializers.ModelSerializer):
    dependent = DependentBriefSerializer(read_only=True)

    class Meta:
        model = MedicalRecord
        fields = [
            'id', 'record_type', 'title', 'file', 'record_date', 'notes',
            'dependent', 'created_at', 'updated_at',
        ]
        read_only_fields = fields


class MedicalRecordCreateSerializer(serializers.ModelSerializer):
    """Metadata fields only — file bytes are validated and attached directly
    in the view (MultiPartParser + manual byte-level checks don't fit
    cleanly into a standard serializers.FileField), by the same
    DiplomaUploadView-style block.

    ``dependent_id`` is optional and write-only, submitted as an ordinary
    multipart form field (not JSON) — this whole serializer is fed from
    ``request.data`` on a multipart request. Resolved to the actual
    Dependent instance (or None) by validate_dependent_id."""

    dependent_id = serializers.UUIDField(required=False, allow_null=True)

    class Meta:
        model = MedicalRecord
        fields = ['record_type', 'title', 'record_date', 'notes', 'dependent_id']

    def validate_dependent_id(self, value):
        return resolve_dependent(self.context['request'].user, value, self.context)

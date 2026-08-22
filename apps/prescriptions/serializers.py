from rest_framework import serializers

from apps.appointments.models import Appointment
from apps.core.i18n.errors import err
from apps.family.serializers import DependentBriefSerializer

from .models import Prescription, PrescriptionItem


class PrescriptionItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = PrescriptionItem
        fields = ['id', 'drug_name', 'dosage', 'frequency', 'duration', 'instructions']
        read_only_fields = ['id']


class PrescriptionSerializer(serializers.ModelSerializer):
    items = PrescriptionItemSerializer(many=True, read_only=True)
    doctor_name = serializers.SerializerMethodField()
    patient_name = serializers.SerializerMethodField()
    dependent = DependentBriefSerializer(read_only=True)

    class Meta:
        model = Prescription
        fields = [
            'id', 'appointment', 'doctor', 'patient', 'doctor_name', 'patient_name',
            'dependent', 'notes', 'items', 'issued_at',
        ]
        read_only_fields = fields

    def get_doctor_name(self, obj):
        return f'{obj.doctor.first_name} {obj.doctor.last_name}'.strip() or obj.doctor.phone

    def get_patient_name(self, obj):
        return f'{obj.patient.first_name} {obj.patient.last_name}'.strip() or obj.patient.phone


class PrescriptionCreateSerializer(serializers.Serializer):
    notes = serializers.CharField(allow_blank=True, default='')
    items = PrescriptionItemSerializer(many=True)

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError(err('prescriptions.at_least_one_item', self.context))
        return value

    def validate(self, attrs):
        appointment = self.context['appointment']
        if appointment.status != Appointment.STATUS_COMPLETED:
            raise serializers.ValidationError(
                err('prescriptions.requires_completed_appointment', self.context)
            )
        if appointment.doctor != self.context['request'].user:
            raise serializers.ValidationError(
                err('prescriptions.not_own_appointment', self.context)
            )
        # hasattr on a OneToOne reverse accessor is unreliable (see
        # ReviewCreateSerializer.validate) — explicit try/except instead.
        try:
            appointment.prescription  # type: ignore[attr-defined]
            raise serializers.ValidationError(err('prescriptions.already_exists', self.context))
        except Prescription.DoesNotExist:
            pass
        return attrs

    def create(self, validated_data):
        appointment = self.context['appointment']
        items_data = validated_data.pop('items')
        prescription = Prescription.objects.create(
            appointment=appointment,
            doctor=appointment.doctor,
            patient=appointment.patient,
            dependent=appointment.dependent,
            notes=validated_data.get('notes', ''),
        )
        PrescriptionItem.objects.bulk_create([
            PrescriptionItem(prescription=prescription, **item) for item in items_data
        ])
        return prescription

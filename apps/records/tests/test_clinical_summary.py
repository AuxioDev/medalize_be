from rest_framework import status

from apps.appointments.models import Appointment
from apps.appointments.tests.test_appointments import (
    AppointmentTestBase, _register_and_login, doctor_payload, patient_payload,
)
from apps.core.models import RecordAccessLog
from apps.records.models import MedicalRecord
from apps.users.models import User

SUMMARY_URL = '/api/records/patients/{}/summary/'
RECORDS_URL = '/api/records/patients/{}/'


class PatientClinicalSummaryTests(AppointmentTestBase):
    def setUp(self):
        super().setUp()
        self.patient.patient_profile.allergies = 'Penicillin'
        self.patient.patient_profile.chronic_conditions = 'Asthma'
        self.patient.patient_profile.medications = 'Ventolin'
        self.patient.patient_profile.blood_type = 'O+'
        self.patient.patient_profile.save()
        self._make_appointment(status=Appointment.STATUS_CONFIRMED)

    def test_doctor_with_shared_history_sees_clinical_summary(self):
        self.as_doctor()
        res = self.client.get(SUMMARY_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['allergies'], 'Penicillin')
        self.assertEqual(res.data['chronic_conditions'], 'Asthma')
        self.assertEqual(res.data['medications'], 'Ventolin')
        self.assertEqual(res.data['blood_type'], 'O+')
        self.assertEqual(res.data['id'], str(self.patient.pk))

    def test_summary_view_writes_an_audit_log_entry(self):
        self.as_doctor()
        self.assertEqual(RecordAccessLog.objects.count(), 0)
        self.client.get(SUMMARY_URL.format(self.patient.pk))
        self.assertEqual(RecordAccessLog.objects.count(), 1)
        entry = RecordAccessLog.objects.get()
        self.assertEqual(entry.accessed_by, self.doctor)
        self.assertEqual(entry.content_object, self.patient.patient_profile)

    def test_doctor_without_shared_history_is_denied(self):
        other_doctor_token = _register_and_login(
            self.client, doctor_payload(phone='+994559998877')
        )
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {other_doctor_token}')
        res = self.client.get(SUMMARY_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(res.data['code'], 'no_shared_history')

    def test_only_cancelled_appointment_history_is_not_enough(self):
        # Isolate from the CONFIRMED appointment setUp() already created.
        Appointment.objects.all().delete()
        self._make_appointment(status=Appointment.STATUS_CANCELLED)
        self.as_doctor()
        res = self.client.get(SUMMARY_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_patient_role_cannot_access_doctor_endpoint(self):
        self.as_patient()
        res = self.client.get(SUMMARY_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_unknown_patient_returns_404(self):
        self.as_doctor()
        import uuid
        res = self.client.get(SUMMARY_URL.format(uuid.uuid4()))
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)


class DoctorPatientRecordListTests(AppointmentTestBase):
    def setUp(self):
        super().setUp()
        self._make_appointment(status=Appointment.STATUS_CONFIRMED)
        self.record = MedicalRecord.objects.create(
            patient=self.patient, title='Blood test', record_type=MedicalRecord.TYPE_LAB_RESULT,
        )

    def test_doctor_with_shared_history_sees_patient_records(self):
        self.as_doctor()
        res = self.client.get(RECORDS_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 1)
        self.assertEqual(res.data['results'][0]['id'], str(self.record.pk))

    def test_records_of_other_patients_are_not_leaked(self):
        _register_and_login(self.client, patient_payload(phone='+994501112299'))
        other_patient = User.objects.get(phone='+994501112299')
        MedicalRecord.objects.create(
            patient=other_patient, title='Not visible', record_type=MedicalRecord.TYPE_OTHER,
        )

        self.as_doctor()
        res = self.client.get(RECORDS_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 1)
        self.assertEqual(res.data['results'][0]['id'], str(self.record.pk))

    def test_doctor_without_shared_history_is_denied(self):
        other_doctor_token = _register_and_login(
            self.client, doctor_payload(phone='+994559998877')
        )
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {other_doctor_token}')
        res = self.client.get(RECORDS_URL.format(self.patient.pk))
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

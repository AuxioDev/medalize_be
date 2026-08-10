from rest_framework import status

from apps.appointments.models import Appointment, AppointmentDispute
from .test_appointments import AppointmentTestBase


def _dispute_url(appointment_id):
    return f'/api/appointments/{appointment_id}/dispute/'


class AppointmentDisputeTests(AppointmentTestBase):
    def setUp(self):
        super().setUp()
        self.appointment = self._make_appointment(status=Appointment.STATUS_NO_SHOW)
        self.as_patient()

    def test_patient_can_dispute_a_no_show(self):
        res = self.client.post(
            _dispute_url(self.appointment.id), {'reason': 'I was actually there on time'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['status'], AppointmentDispute.STATUS_OPEN)
        dispute = AppointmentDispute.objects.get(appointment=self.appointment)
        self.assertEqual(dispute.filed_by, self.patient)
        self.assertEqual(dispute.reason, 'I was actually there on time')

    def test_reposting_while_open_returns_the_same_dispute(self):
        first = self.client.post(
            _dispute_url(self.appointment.id), {'reason': 'First reason'}, format='json',
        )
        second = self.client.post(
            _dispute_url(self.appointment.id), {'reason': 'Second reason'}, format='json',
        )
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data['id'], second.data['id'])
        self.assertEqual(AppointmentDispute.objects.filter(appointment=self.appointment).count(), 1)

    def test_cannot_dispute_a_non_no_show_appointment(self):
        confirmed = self._make_appointment(
            status=Appointment.STATUS_CONFIRMED, starts_at=self._future_dt(14),
        )
        res = self.client.post(_dispute_url(confirmed.id), {'reason': 'nope'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

    def test_requires_reason(self):
        res = self.client.post(_dispute_url(self.appointment.id), {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_doctor_cannot_dispute(self):
        self.as_doctor()
        res = self.client.post(_dispute_url(self.appointment.id), {'reason': 'x'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_cannot_dispute_someone_elses_appointment(self):
        from .test_appointments import _register_and_login, patient_payload
        other_token = _register_and_login(
            self.client, patient_payload(email='other-patient@test.com'),
        )
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {other_token}')
        res = self.client.post(_dispute_url(self.appointment.id), {'reason': 'x'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_get_returns_filed_dispute(self):
        self.client.post(_dispute_url(self.appointment.id), {'reason': 'x'}, format='json')
        res = self.client.get(_dispute_url(self.appointment.id))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['reason'], 'x')

    def test_get_without_a_filed_dispute_returns_404(self):
        res = self.client.get(_dispute_url(self.appointment.id))
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

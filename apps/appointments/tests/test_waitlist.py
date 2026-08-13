from django.contrib.auth import get_user_model
from rest_framework import status

from apps.appointments.models import Waitlist

from .test_appointments import AppointmentTestBase

User = get_user_model()

WAITLIST_URL = '/api/waitlist/'


def _create_verified_doctor(phone, first_name, last_name):
    doctor = User.objects.create_user(
        phone=phone, password='Pass1234', role='doctor',
        first_name=first_name, last_name=last_name,
    )
    doctor.doctor_profile.is_verified = True
    doctor.doctor_profile.save(update_fields=['is_verified'])
    return doctor


class WaitlistScopedFilterTests(AppointmentTestBase):
    """GET /waitlist/?doctor_id=X — the scoped lookup doctor_detail_screen.dart
    uses instead of fetching the patient's whole waitlist just to check one
    doctor."""

    def setUp(self):
        super().setUp()
        self.other_doctor = _create_verified_doctor('+994501000009', 'Nino', 'Other')
        self.as_patient()
        self.client.post(WAITLIST_URL, {'doctor_id': str(self.doctor.pk)}, format='json')
        self.client.post(WAITLIST_URL, {'doctor_id': str(self.other_doctor.pk)}, format='json')

    def test_unfiltered_returns_every_entry(self):
        res = self.client.get(WAITLIST_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data), 2)

    def test_filtered_by_doctor_id_returns_only_that_entry(self):
        res = self.client.get(WAITLIST_URL, {'doctor_id': str(self.doctor.pk)})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data), 1)
        self.assertEqual(res.data[0]['doctor_id'], str(self.doctor.pk))

    def test_filtered_by_a_doctor_not_on_the_waitlist_returns_empty(self):
        third = _create_verified_doctor('+994501000010', 'Kamran', 'Third')
        res = self.client.get(WAITLIST_URL, {'doctor_id': str(third.pk)})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data, [])

    def test_scoped_lookup_never_leaks_another_patient_s_entries(self):
        other_patient = User.objects.create_user(
            phone='+994501000011', password='Pass1234', role='patient',
            first_name='Other', last_name='Patient',
        )
        Waitlist.objects.create(patient=other_patient, doctor=self.doctor)

        res = self.client.get(WAITLIST_URL, {'doctor_id': str(self.doctor.pk)})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data), 1)

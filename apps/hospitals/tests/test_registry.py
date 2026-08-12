from rest_framework import status

from apps.appointments.tests.test_appointments import AppointmentTestBase, _register_and_login, doctor_payload
from apps.doctors.models import Workplace
from apps.hospitals.models import Hospital
from apps.users.models import User

from .base import HOSPITALS_URL


class RegistryCreateTests(AppointmentTestBase):
    """AppointmentTestBase gives a verified doctor (self.doctor) and a
    patient (self.patient) with tokens — exactly what the registry
    endpoints need."""

    def test_doctor_can_create_registry_entry_from_free_text(self):
        self.as_doctor()
        res = self.client.post(HOSPITALS_URL, {'name': 'New City Clinic', 'city': 'baku'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['status'], Hospital.STATUS_PENDING_REVIEW)
        self.assertEqual(res.data['name'], 'New City Clinic')

    def test_duplicate_name_returns_existing_entry_not_a_second_row(self):
        self.as_doctor()
        first = self.client.post(HOSPITALS_URL, {'name': 'Bakı Klinikası', 'city': 'baku'}, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        second = self.client.post(HOSPITALS_URL, {'name': 'Baki Klinikasi', 'city': 'baku'}, format='json')
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data['id'], first.data['id'])
        self.assertEqual(Hospital.objects.count(), 1)

    def test_duplicate_detection_is_scoped_to_city(self):
        self.as_doctor()
        first = self.client.post(HOSPITALS_URL, {'name': 'Central Hospital', 'city': 'baku'}, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        second = self.client.post(HOSPITALS_URL, {'name': 'Central Hospital', 'city': 'ganja'}, format='json')
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(second.data['id'], first.data['id'])
        self.assertEqual(Hospital.objects.count(), 2)

    def test_new_entry_is_visible_to_other_doctors_immediately(self):
        self.as_doctor()
        create_res = self.client.post(HOSPITALS_URL, {'name': 'Fresh Clinic', 'city': 'baku'}, format='json')
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)

        token2 = _register_and_login(self.client, doctor_payload(phone='+994551000301'))
        doc2 = User.objects.get(phone='+994551000301')
        doc2.doctor_profile.is_verified = True
        doc2.doctor_profile.save(update_fields=['is_verified'])
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token2}')

        list_res = self.client.get(HOSPITALS_URL, {'city': 'baku'})
        names = [row['name'] for row in list_res.data['results']]
        self.assertIn('Fresh Clinic', names)

    def test_merged_and_rejected_entries_excluded_from_search(self):
        rejected = Hospital.objects.create(name='Junk Entry', city='baku', status=Hospital.STATUS_REJECTED)
        merged = Hospital.objects.create(name='Absorbed Clinic', city='baku', status=Hospital.STATUS_MERGED)
        self.as_doctor()

        res = self.client.get(HOSPITALS_URL, {'city': 'baku'})
        ids = [row['id'] for row in res.data['results']]
        self.assertNotIn(str(rejected.id), ids)
        self.assertNotIn(str(merged.id), ids)

    def test_confirmed_entries_are_visible(self):
        confirmed = Hospital.objects.create(name='Vetted Hospital', city='baku', status=Hospital.STATUS_CONFIRMED)
        self.as_doctor()
        res = self.client.get(HOSPITALS_URL, {'city': 'baku'})
        ids = [row['id'] for row in res.data['results']]
        self.assertIn(str(confirmed.id), ids)

    def test_patient_cannot_create_registry_entry(self):
        self.as_patient()
        res = self.client.post(HOSPITALS_URL, {'name': 'X', 'city': 'baku'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_unverified_doctor_cannot_create_registry_entry(self):
        token = _register_and_login(self.client, doctor_payload(phone='+994551000302'))
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        res = self.client.post(HOSPITALS_URL, {'name': 'X', 'city': 'baku'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_can_list_registry(self):
        # AllowAny by design: a not-yet-registered hospital must be able to
        # search the registry for itself before it has any account or token
        # — see apps.users.serializers.RegisterSerializer's claim-or-create
        # branch and HospitalListCreateView's docstring.
        self.client.credentials()
        res = self.client.get(HOSPITALS_URL, {'city': 'baku'})
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_anonymous_cannot_add_a_registry_entry(self):
        # POST stays doctor-only — only GET (search) is public.
        self.client.credentials()
        res = self.client.post(HOSPITALS_URL, {'name': 'X', 'city': 'baku'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_anonymous_can_view_hospital_detail_including_logo_field(self):
        # HospitalDetailView is AllowAny (same posture as the list above) —
        # exercised here since no other test hits it directly. `logo` is
        # asserted for the QR_SHARE_PROFILE_PLAN.md share-preview page.
        hospital = Hospital.objects.create(name='Vetted Hospital', city='baku', status=Hospital.STATUS_CONFIRMED)
        self.client.credentials()
        res = self.client.get(f'{HOSPITALS_URL}{hospital.id}/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('logo', res.data)
        self.assertIsNone(res.data['logo'])


class PublicHospitalDoctorsTests(AppointmentTestBase):
    """GET /api/hospitals/<id>/doctors/ — the public roster (Phase 4).
    AppointmentTestBase gives a verified, entitled doctor (self.doctor) and
    a workplace (self.workplace) with no hospital link yet."""

    def _url(self, hospital_id):
        return f'{HOSPITALS_URL}{hospital_id}/doctors/'

    def setUp(self):
        super().setUp()
        self.hospital = Hospital.objects.create(
            name='Roster Hospital', city='baku', status=Hospital.STATUS_CONFIRMED,
        )
        self.workplace.hospital = self.hospital
        self.workplace.save(update_fields=['hospital'])

    def test_returns_doctors_linked_to_this_hospital_without_auth(self):
        self.client.credentials()
        res = self.client.get(self._url(self.hospital.id))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.data), 1)
        self.assertEqual(res.data[0]['id'], str(self.doctor.id))
        # A roster row is intentionally lighter than the full share preview.
        self.assertNotIn('workplaces', res.data[0])
        self.assertNotIn('bio', res.data[0])

    def test_excludes_doctors_at_other_hospitals(self):
        other_hospital = Hospital.objects.create(
            name='Other Hospital', city='baku', status=Hospital.STATUS_CONFIRMED,
        )
        self.client.credentials()
        res = self.client.get(self._url(other_hospital.id))
        self.assertEqual(res.data, [])

    def test_excludes_unverified_doctors(self):
        self.doctor.doctor_profile.is_verified = False
        self.doctor.doctor_profile.save(update_fields=['is_verified'])
        self.client.credentials()
        res = self.client.get(self._url(self.hospital.id))
        self.assertEqual(res.data, [])

    def test_unknown_hospital_returns_404(self):
        self.client.credentials()
        res = self.client.get(self._url('00000000-0000-0000-0000-000000000000'))
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_a_doctor_with_multiple_workplaces_at_the_same_hospital_is_not_duplicated(self):
        Workplace.objects.create(
            doctor=self.doctor, hospital=self.hospital, name='Second wing',
            address='456 Side St', city='baku', region='baku', type='clinic',
        )
        self.client.credentials()
        res = self.client.get(self._url(self.hospital.id))
        self.assertEqual(len(res.data), 1)

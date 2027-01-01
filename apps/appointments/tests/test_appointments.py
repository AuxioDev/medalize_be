import datetime
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.appointments.models import Appointment, Review
from apps.doctors.models import Workplace, WorkingHours

User = get_user_model()

REGISTER_URL = '/api/auth/register/'
LOGIN_URL = '/api/auth/login/'
DOCTORS_URL = '/api/doctors/'
APPOINTMENTS_URL = '/api/appointments/'
DOCTOR_APPOINTMENTS_URL = '/api/doctor/appointments/'


def doctor_payload(**kwargs):
    data = {'phone': '+994551234567', 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'doctor', 'first_name': 'John', 'last_name': 'Smith', 'privacy_consent': True}
    data.update(kwargs)
    return data


def patient_payload(**kwargs):
    data = {'phone': '+994501234567', 'password': 'Pass1234', 'password_confirm': 'Pass1234',
            'role': 'patient', 'first_name': 'Jane', 'last_name': 'Doe', 'privacy_consent': True}
    data.update(kwargs)
    return data


def _register_and_login(client, payload):
    cache.clear()
    client.post(REGISTER_URL, payload, format='json')
    # Registration no longer leaves an account immediately loggable-in — see
    # RegisterSerializer.create()/CustomTokenObtainPairSerializer.validate()
    # (B-H3, phone verification gate). Every other app's tests go through
    # this one shared helper, so short-circuiting the verification step here
    # (rather than actually exercising the OTP flow, which
    # apps.users.tests.test_auth covers directly) keeps the rest of the
    # suite testing its own domain instead of phone verification.
    User.objects.filter(phone=payload['phone']).update(is_phone_verified=True)
    cache.clear()
    res = client.post(LOGIN_URL, {'phone': payload['phone'], 'password': payload['password']}, format='json')
    cache.clear()
    return res.data['access']


class AppointmentTestBase(APITestCase):
    """A verified doctor with one workplace + a patient, both with tokens."""

    def setUp(self):
        self.doctor_token = _register_and_login(self.client, doctor_payload())
        self.doctor = User.objects.get(phone='+994551234567')
        self.doctor.doctor_profile.is_verified = True
        self.doctor.doctor_profile.save(update_fields=['is_verified'])

        self.patient_token = _register_and_login(self.client, patient_payload())
        self.patient = User.objects.get(phone='+994501234567')

        self.workplace = Workplace.objects.create(
            doctor=self.doctor, name='Test Clinic', address='123 Main St',
            city='baku', region='baku', type='clinic',
        )
        # A date 8 days out, with that weekday's working hours active 09:00–17:00.
        self.future_date = (timezone.now() + datetime.timedelta(days=8)).date()
        WorkingHours.objects.create(
            workplace=self.workplace, weekday=self.future_date.weekday(),
            start_time='09:00', end_time='17:00', is_active=True,
        )

    def as_patient(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.patient_token}')

    def as_doctor(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.doctor_token}')

    def _future_dt(self, hour=10, minute=0):
        return timezone.make_aware(
            datetime.datetime.combine(self.future_date, datetime.time(hour, minute))
        )

    def _make_appointment(self, **kwargs):
        starts = kwargs.pop('starts_at', self._future_dt(10))
        ends = kwargs.pop('ends_at', starts + datetime.timedelta(minutes=30))
        data = dict(
            doctor=self.doctor, patient=self.patient, workplace=self.workplace,
            starts_at=starts, ends_at=ends,
        )
        data.update(kwargs)
        return Appointment.objects.create(**data)


class DoctorDiscoveryTests(AppointmentTestBase):
    def test_list_doctors_returns_verified_doctor(self):
        self.as_patient()
        res = self.client.get(DOCTORS_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 1)

    def test_list_doctors_excludes_unverified(self):
        self.doctor.doctor_profile.is_verified = False
        self.doctor.doctor_profile.save(update_fields=['is_verified'])
        self.as_patient()
        res = self.client.get(DOCTORS_URL)
        self.assertEqual(res.data['count'], 0)

    def test_list_doctors_requires_auth(self):
        res = self.client.get(DOCTORS_URL)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_list_doctors_filter_by_name(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}?name=John')
        self.assertEqual(res.data['count'], 1)
        res = self.client.get(f'{DOCTORS_URL}?name=Nobody')
        self.assertEqual(res.data['count'], 0)

    def test_list_doctors_filter_by_city_key(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}?city=baku')
        self.assertEqual(res.data['count'], 1)
        res = self.client.get(f'{DOCTORS_URL}?city=ganja')
        self.assertEqual(res.data['count'], 0)

    def test_list_doctors_filter_by_city_free_text_alias(self):
        # 'Bakı' (Azerbaijani spelling) must resolve to the same canonical
        # key as 'baku' — see apps.core.i18n.resolve_city_key.
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}?city=Bakı')
        self.assertEqual(res.data['count'], 1)

    def test_list_doctors_filter_by_unresolvable_city_returns_empty(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}?city=Atlantis')
        self.assertEqual(res.data['count'], 0)

    def test_list_doctors_filter_by_region(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}?region=baku')
        self.assertEqual(res.data['count'], 1)
        res = self.client.get(f'{DOCTORS_URL}?region=karabakh')
        self.assertEqual(res.data['count'], 0)

    def test_doctor_detail_returns_200(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}{self.doctor.pk}/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('workplaces', res.data)

    def test_doctor_detail_unknown_id_returns_404(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}{uuid.uuid4()}/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)


class PublicDoctorShareTests(AppointmentTestBase):
    """Anonymous share-link/QR-code preview — see QR_SHARE_PROFILE_PLAN.md
    Phase 0. No self.as_patient()/self.as_doctor() call in these tests: the
    whole point of this endpoint is that it works with no credentials."""

    def _url(self, doctor_id):
        return f'{DOCTORS_URL}{doctor_id}/public/'

    def test_returns_200_without_auth(self):
        res = self.client.get(self._url(self.doctor.pk))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIn('workplaces', res.data)
        self.assertEqual(res.data['id'], str(self.doctor.pk))

    def test_omits_booking_fields(self):
        res = self.client.get(self._url(self.doctor.pk))
        self.assertNotIn('consultation_fee', res.data)
        self.assertNotIn('next_slot_at', res.data)
        self.assertNotIn('distance_km', res.data)
        self.assertNotIn('is_promoted', res.data)

    def test_unknown_id_returns_404(self):
        res = self.client.get(self._url(uuid.uuid4()))
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_unverified_doctor_returns_404(self):
        self.doctor.doctor_profile.is_verified = False
        self.doctor.doctor_profile.save(update_fields=['is_verified'])
        res = self.client.get(self._url(self.doctor.pk))
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_lang_query_param_localizes_specialization(self):
        self.doctor.doctor_profile.specialization = 'cardiology'
        self.doctor.doctor_profile.save(update_fields=['specialization'])
        res = self.client.get(f'{self._url(self.doctor.pk)}?lang=ru')
        self.assertEqual(res.data['specialization_display'], 'Кардиология')


class SlotTests(AppointmentTestBase):
    def _slots_url(self, date=None, workplace=None):
        date = date or self.future_date.isoformat()
        workplace = workplace if workplace is not None else self.workplace.pk
        return f'{DOCTORS_URL}{self.doctor.pk}/slots/?date={date}&workplace_id={workplace}'

    def test_slots_returns_full_day(self):
        self.as_patient()
        res = self.client.get(self._slots_url())
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        # 09:00–17:00 at 30 min = 16 slots.
        self.assertEqual(len(res.data['slots']), 16)

    def test_slots_missing_date_returns_400(self):
        self.as_patient()
        res = self.client.get(f'{DOCTORS_URL}{self.doctor.pk}/slots/?workplace_id={self.workplace.pk}')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_slots_invalid_date_returns_400(self):
        self.as_patient()
        res = self.client.get(self._slots_url(date='not-a-date'))
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_slots_inactive_weekday_returns_empty(self):
        # A date whose weekday has no active working hours.
        other = self.future_date + datetime.timedelta(days=1)
        self.as_patient()
        res = self.client.get(self._slots_url(date=other.isoformat()))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['slots'], [])

    def test_slots_excludes_booked_window(self):
        self._make_appointment(starts_at=self._future_dt(10), status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.get(self._slots_url())
        starts = [s['starts_at'] for s in res.data['slots']]
        booked = self._future_dt(10).isoformat()
        self.assertNotIn(booked, starts)
        self.assertEqual(len(res.data['slots']), 15)

    def test_slots_unknown_workplace_returns_404(self):
        self.as_patient()
        res = self.client.get(self._slots_url(workplace=uuid.uuid4()))
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)


class BookingTests(AppointmentTestBase):
    def _booking_payload(self, **kwargs):
        data = {
            'doctor_id': str(self.doctor.pk),
            'workplace_id': str(self.workplace.pk),
            'starts_at': self._future_dt(11).isoformat(),
            'reason': 'Checkup',
        }
        data.update(kwargs)
        return data

    def test_patient_can_book_returns_201(self):
        self.as_patient()
        res = self.client.post(APPOINTMENTS_URL, self._booking_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['status'], Appointment.STATUS_PENDING)
        self.assertEqual(res.data['reason'], 'Checkup')

    def test_booking_in_past_returns_400(self):
        self.as_patient()
        past = (timezone.now() - datetime.timedelta(days=1)).isoformat()
        res = self.client.post(APPOINTMENTS_URL, self._booking_payload(starts_at=past), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_booking_overlapping_slot_returns_400(self):
        self._make_appointment(starts_at=self._future_dt(11), status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.post(APPOINTMENTS_URL, self._booking_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_booking_unknown_doctor_returns_400(self):
        self.as_patient()
        res = self.client.post(
            APPOINTMENTS_URL, self._booking_payload(doctor_id=str(uuid.uuid4())), format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_doctor_cannot_book(self):
        self.as_doctor()
        res = self.client.post(APPOINTMENTS_URL, self._booking_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_booking_requires_auth(self):
        res = self.client.post(APPOINTMENTS_URL, self._booking_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_booking_offgrid_time_returns_400(self):
        # 11:15 is not a multiple of the 30-min slot grid from 09:00 → rejected.
        self.as_patient()
        res = self.client.post(
            APPOINTMENTS_URL,
            self._booking_payload(starts_at=self._future_dt(11, 15).isoformat()),
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)


class DependentBookingTests(AppointmentTestBase):
    """dependent_id validation on BookingSerializer — accepts the patient's
    own active dependent, rejects anything else. See
    apps.family.services.resolve_dependent, shared by medications/records."""

    def _booking_payload(self, **kwargs):
        data = {
            'doctor_id': str(self.doctor.pk),
            'workplace_id': str(self.workplace.pk),
            'starts_at': self._future_dt(11).isoformat(),
            'reason': 'Checkup',
        }
        data.update(kwargs)
        return data

    def setUp(self):
        super().setUp()
        from apps.family.models import Dependent
        self.dependent = Dependent.objects.create(
            managed_by=self.patient, first_name='Kid', last_name='Doe', relationship='child',
        )

    def test_booking_with_own_active_dependent_returns_201(self):
        self.as_patient()
        res = self.client.post(
            APPOINTMENTS_URL, self._booking_payload(dependent_id=str(self.dependent.id)), format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['dependent']['id'], str(self.dependent.id))
        self.assertEqual(res.data['dependent']['first_name'], 'Kid')
        # patient stays the account owner — untouched by dependent_id.
        self.assertEqual(res.data['patient']['id'], str(self.patient.id))
        appointment = Appointment.objects.get(pk=res.data['id'])
        self.assertEqual(appointment.dependent_id, self.dependent.id)
        self.assertEqual(appointment.patient_id, self.patient.id)

    def test_booking_without_dependent_id_leaves_dependent_null(self):
        self.as_patient()
        res = self.client.post(APPOINTMENTS_URL, self._booking_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(res.data['dependent'])

    def test_booking_with_someone_elses_dependent_returns_400(self):
        other_token = _register_and_login(self.client, patient_payload(phone='+994501112233'))
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {other_token}')
        res = self.client.post(
            APPOINTMENTS_URL, self._booking_payload(dependent_id=str(self.dependent.id)), format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('dependent_id', res.data['errors'])

    def test_booking_with_nonexistent_dependent_returns_400(self):
        self.as_patient()
        res = self.client.post(
            APPOINTMENTS_URL, self._booking_payload(dependent_id=str(uuid.uuid4())), format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('dependent_id', res.data['errors'])

    def test_booking_with_inactive_dependent_returns_400(self):
        self.dependent.is_active = False
        self.dependent.save(update_fields=['is_active'])
        self.as_patient()
        res = self.client.post(
            APPOINTMENTS_URL, self._booking_payload(dependent_id=str(self.dependent.id)), format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('dependent_id', res.data['errors'])


class ConcurrencySafetyTests(AppointmentTestBase):
    def test_db_rejects_overlapping_active_appointments(self):
        from django.db import IntegrityError, transaction
        self._make_appointment(
            starts_at=self._future_dt(10), status=Appointment.STATUS_CONFIRMED
        )
        # Direct insert bypassing the view — the exclusion constraint must still
        # block a second active appointment overlapping the same doctor's slot.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self._make_appointment(
                    starts_at=self._future_dt(10, 15), status=Appointment.STATUS_PENDING
                )

    def test_db_allows_overlap_when_other_is_cancelled(self):
        from django.db import transaction
        self._make_appointment(
            starts_at=self._future_dt(10), status=Appointment.STATUS_CANCELLED
        )
        with transaction.atomic():
            appt = self._make_appointment(
                starts_at=self._future_dt(10), status=Appointment.STATUS_PENDING
            )
        self.assertEqual(appt.status, Appointment.STATUS_PENDING)


class PatientAppointmentTests(AppointmentTestBase):
    def test_list_returns_only_own(self):
        other = User.objects.create_user(
            phone='+994501112233', password='Pass1234', role='patient',
            first_name='P', last_name='2',
        )
        self._make_appointment()
        self._make_appointment(patient=other, starts_at=self._future_dt(12))
        self.as_patient()
        res = self.client.get(APPOINTMENTS_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 1)

    def test_list_status_filter(self):
        self._make_appointment(status=Appointment.STATUS_PENDING)
        self._make_appointment(starts_at=self._future_dt(12), status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}?status=confirmed')
        self.assertEqual(res.data['count'], 1)

    def test_detail_returns_200(self):
        appt = self._make_appointment()
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_cannot_view_other_patients_appointment(self):
        other = User.objects.create_user(
            phone='+994501112233', password='Pass1234', role='patient',
            first_name='P', last_name='2',
        )
        appt = self._make_appointment(patient=other)
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_cancel_pending_returns_200_with_refund_info(self):
        # No hard block anymore (phase-1 money-handling audit) — cancelling
        # is always allowed for pending/confirmed appointments; the response
        # body now carries refund_eligible/payment instead of a bare 204.
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_patient()
        res = self.client.delete(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data['refund_eligible'])
        self.assertIsNone(res.data['payment'])  # never paid for
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_CANCELLED)

    def test_cancel_completed_returns_409(self):
        appt = self._make_appointment(status=Appointment.STATUS_COMPLETED)
        self.as_patient()
        res = self.client.delete(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

    def test_cancel_within_2_hours_succeeds_without_refund(self):
        # The old hard block is gone: cancelling inside the window now
        # succeeds (frees the slot for the doctor/waitlist instead of
        # leaving the patient stuck with a booking they can't act on) but
        # is not refund-eligible.
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(starts_at=soon, status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.delete(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data['refund_eligible'])
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_CANCELLED)

    def test_reschedule_from_requires_rescheduling_bypasses_2h_window(self):
        # The doctor asked to move it, so even if the original slot is within the
        # 2-hour window the patient must still be able to pick a new time.
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(
            starts_at=soon, status=Appointment.STATUS_REQUIRES_RESCHEDULING,
        )
        new_time = self._future_dt(11)
        self.as_patient()
        res = self.client.patch(
            f'{APPOINTMENTS_URL}{appt.pk}/reschedule/',
            {'starts_at': new_time.isoformat()}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_PENDING)

    def test_can_cancel_flags_true_for_future_confirmed(self):
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertTrue(res.data['can_cancel'])
        self.assertTrue(res.data['can_reschedule'])
        self.assertTrue(res.data['cancellation_refund_eligible'])

    def test_can_cancel_stays_true_within_window_but_refund_is_not_eligible(self):
        # Cancellation itself is never blocked by the window — only the
        # refund is (see PatientAppointmentDetailView.delete).
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(starts_at=soon, status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertTrue(res.data['can_cancel'])
        self.assertFalse(res.data['cancellation_refund_eligible'])

    def test_can_reschedule_flag_true_for_requires_rescheduling(self):
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(
            starts_at=soon, status=Appointment.STATUS_REQUIRES_RESCHEDULING,
        )
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertTrue(res.data['can_cancel'])
        self.assertTrue(res.data['cancellation_refund_eligible'])
        self.assertTrue(res.data['can_reschedule'])

    def test_can_cancel_respects_per_doctor_window(self):
        # Doctor widens the window to 24h → an appointment 5h away is no
        # longer refund-eligible (would be under the default 2h window),
        # though still cancellable.
        self.doctor.doctor_profile.cancellation_window_hours = 24
        self.doctor.doctor_profile.save(update_fields=['cancellation_window_hours'])
        in_5h = timezone.now() + datetime.timedelta(hours=5)
        appt = self._make_appointment(starts_at=in_5h, status=Appointment.STATUS_CONFIRMED)
        self.as_patient()
        res = self.client.get(f'{APPOINTMENTS_URL}{appt.pk}/')
        self.assertTrue(res.data['can_cancel'])
        self.assertFalse(res.data['cancellation_refund_eligible'])


class DoctorAppointmentTests(AppointmentTestBase):
    def test_doctor_list_returns_only_own(self):
        self._make_appointment()
        self.as_doctor()
        res = self.client.get(DOCTOR_APPOINTMENTS_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['count'], 1)

    def test_patient_cannot_use_doctor_list(self):
        self.as_patient()
        res = self.client.get(DOCTOR_APPOINTMENTS_URL)
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_doctor_list_invalid_date_filter_returns_400(self):
        self.as_doctor()
        res = self.client.get(f'{DOCTOR_APPOINTMENTS_URL}?date=bad')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_confirm_pending_appointment(self):
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'confirmed'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Appointment.STATUS_CONFIRMED)

    def test_decline_pending_appointment(self):
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'declined'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Appointment.STATUS_DECLINED)

    def test_confirm_non_pending_returns_409(self):
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'confirmed'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

    def test_status_invalid_value_returns_400(self):
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'banana'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_request_reschedule_on_confirmed(self):
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/',
            {'status': 'requires_rescheduling'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Appointment.STATUS_REQUIRES_RESCHEDULING)

    def test_request_reschedule_on_pending_returns_409(self):
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/',
            {'status': 'requires_rescheduling'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

    def test_mark_no_show_on_confirmed(self):
        # Must have already started — see test_cannot_mark_no_show_before_start.
        past = timezone.now() - datetime.timedelta(minutes=5)
        appt = self._make_appointment(
            starts_at=past, ends_at=past + datetime.timedelta(minutes=30),
            status=Appointment.STATUS_CONFIRMED,
        )
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/',
            {'status': 'no_show'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Appointment.STATUS_NO_SHOW)

    def test_cannot_mark_no_show_before_start(self):
        # A doctor must not be able to mark a visit no-show before it has
        # even started — mirrors the analogous guard on STATUS_COMPLETED.
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)  # starts_at is in the future
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/',
            {'status': 'no_show'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_CONFIRMED)

    def _ended_visit(self, hours_ago, **kwargs):
        ends = timezone.now() - datetime.timedelta(hours=hours_ago)
        return self._make_appointment(
            starts_at=ends - datetime.timedelta(minutes=30), ends_at=ends,
            status=Appointment.STATUS_COMPLETED, **kwargs,
        )

    def _mark_no_show(self, appt):
        self.as_doctor()
        return self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'no_show'}, format='json',
        )

    def test_auto_completed_visit_can_be_corrected_to_no_show(self):
        appt = self._ended_visit(hours_ago=1)
        self.as_doctor()
        detail = self.client.get(f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/')
        self.assertTrue(detail.data['can_mark_no_show'])
        res = self._mark_no_show(appt)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Appointment.STATUS_NO_SHOW)

    def test_no_show_correction_expires(self):
        res = self._mark_no_show(self._ended_visit(hours_ago=25))
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

    def test_no_show_correction_refused_once_visit_has_a_review(self):
        appt = self._ended_visit(hours_ago=1)
        Review.objects.create(
            appointment=appt, doctor=self.doctor, patient=self.patient, rating=5,
        )
        self.assertEqual(self._mark_no_show(appt).status_code, status.HTTP_409_CONFLICT)

    def test_doctor_can_cancel_after_requesting_reschedule(self):
        appt = self._make_appointment(status=Appointment.STATUS_REQUIRES_RESCHEDULING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'cancelled'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

    def test_mark_no_show_on_pending_returns_409(self):
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/',
            {'status': 'no_show'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)

    def test_cannot_complete_appointment_before_start_time(self):
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)  # starts_at is in the future
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'completed'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        appt.refresh_from_db()
        self.assertEqual(appt.status, Appointment.STATUS_CONFIRMED)

    def test_can_complete_appointment_once_started(self):
        past = timezone.now() - datetime.timedelta(minutes=5)
        appt = self._make_appointment(
            starts_at=past, ends_at=past + datetime.timedelta(minutes=30),
            status=Appointment.STATUS_CONFIRMED,
        )
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'completed'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['status'], Appointment.STATUS_COMPLETED)

    def test_update_notes(self):
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/notes/', {'notes': 'Patient is fine'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['notes'], 'Patient is fine')

    def test_doctor_cannot_touch_other_doctors_appointment(self):
        other = User.objects.create_user(
            phone='+994551112233', password='Pass1234', role='doctor',
            first_name='D', last_name='2',
        )
        appt = self._make_appointment(doctor=other, status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'confirmed'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)


class DoctorStatsCountingTests(AppointmentTestBase):
    def _stats(self, *statuses):
        for n, value in enumerate(statuses):
            self._make_appointment(
                starts_at=timezone.now() + datetime.timedelta(minutes=30 * n), status=value,
            )
        self.as_doctor()
        return self.client.get('/api/doctor/stats/').data

    def test_completed_and_missed_visits_count_as_accepted(self):
        data = self._stats(
            Appointment.STATUS_COMPLETED, Appointment.STATUS_NO_SHOW,
            Appointment.STATUS_CONFIRMED, Appointment.STATUS_DECLINED,
        )
        self.assertEqual(data['acceptance_rate'], 75)

    def test_called_off_visits_are_not_counted_in_the_month(self):
        data = self._stats(
            Appointment.STATUS_COMPLETED, Appointment.STATUS_CANCELLED, Appointment.STATUS_DECLINED,
        )
        self.assertEqual(data['appointments_this_month'], 1)


class DoctorLateCancellationTrackingTests(AppointmentTestBase):
    """doctor_cancelled_late is an accountability/stats signal only — it
    never blocks the cancellation and has no bearing on the refund (see
    apps.payments.tests.test_payments.DoctorCancelRefundTests for the
    refund side of this same trigger point)."""

    STATS_URL = '/api/doctor/stats/'

    def test_cancel_within_window_flags_late_cancellation(self):
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(starts_at=soon, status=Appointment.STATUS_CONFIRMED)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'cancelled'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        appt.refresh_from_db()
        self.assertTrue(appt.doctor_cancelled_late)

    def test_cancel_outside_window_does_not_flag_late_cancellation(self):
        appt = self._make_appointment(status=Appointment.STATUS_CONFIRMED)  # 8 days out
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'cancelled'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        appt.refresh_from_db()
        self.assertFalse(appt.doctor_cancelled_late)

    def test_cancelling_a_still_pending_appointment_does_not_flag_late(self):
        # Late-cancellation tracking is specifically about letting a patient
        # down on a booking they believed was CONFIRMED — cancelling a
        # still-PENDING request doesn't carry the same meaning.
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(starts_at=soon, status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'cancelled'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        appt.refresh_from_db()
        self.assertFalse(appt.doctor_cancelled_late)

    def test_declining_a_pending_appointment_does_not_flag_late(self):
        appt = self._make_appointment(status=Appointment.STATUS_PENDING)
        self.as_doctor()
        res = self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'declined'}, format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        appt.refresh_from_db()
        self.assertFalse(appt.doctor_cancelled_late)

    def test_late_cancellation_count_surfaced_in_doctor_stats(self):
        soon = timezone.now() + datetime.timedelta(hours=1)
        appt = self._make_appointment(starts_at=soon, status=Appointment.STATUS_CONFIRMED)
        self.as_doctor()
        self.client.patch(
            f'{DOCTOR_APPOINTMENTS_URL}{appt.pk}/status/', {'status': 'cancelled'}, format='json'
        )
        res = self.client.get(self.STATS_URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['late_cancellations_this_month'], 1)

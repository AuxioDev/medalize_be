import datetime
from unittest.mock import patch

from django.utils import timezone

from apps.appointments.models import Appointment
from apps.appointments.tests.test_appointments import DOCTORS_URL, AppointmentTestBase
from apps.doctors.models import BlockedPeriod, WorkingHours
from apps.notifications.tasks import notify_blocked_period_patients


class BakuDayTests(AppointmentTestBase):
    """Between 00:00 and 04:00 in Baku the UTC date is still yesterday's."""

    def test_passed_slots_are_hidden_at_night(self):
        day = timezone.localdate() + datetime.timedelta(days=1)
        WorkingHours.objects.update_or_create(
            workplace=self.workplace, weekday=day.weekday(),
            defaults={'start_time': '00:00', 'end_time': '04:00', 'is_active': True},
        )
        night = timezone.make_aware(datetime.datetime.combine(day, datetime.time(2, 15)))
        self.as_patient()
        with patch('django.utils.timezone.now', return_value=night):
            res = self.client.get(
                f'{DOCTORS_URL}{self.doctor.pk}/slots/'
                f'?date={day.isoformat()}&workplace_id={self.workplace.pk}'
            )
        starts = [s['starts_at'][11:16] for s in res.data['slots']]
        self.assertEqual(starts, ['02:30', '03:00', '03:30'])


class BlockedPeriodNotificationTests(AppointmentTestBase):
    def test_only_visits_still_ahead_must_be_rescheduled(self):
        now = timezone.now()
        hour = datetime.timedelta(hours=1)
        started = self._make_appointment(
            starts_at=now - hour, status=Appointment.STATUS_CONFIRMED)
        ahead = self._make_appointment(
            starts_at=now + hour, status=Appointment.STATUS_CONFIRMED)
        period = BlockedPeriod.objects.create(
            doctor=self.doctor, starts_at=now - 3 * hour, ends_at=now + 3 * hour)

        notify_blocked_period_patients(str(period.id))

        started.refresh_from_db()
        ahead.refresh_from_db()
        self.assertEqual(started.status, Appointment.STATUS_CONFIRMED)
        self.assertEqual(ahead.status, Appointment.STATUS_REQUIRES_RESCHEDULING)

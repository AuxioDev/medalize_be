import datetime

from django.test import SimpleTestCase

from apps.notifications.tasks import _local_date_str


class LocalDateStrTests(SimpleTestCase):
    """Regression guard: notification messages (booking confirmed/cancelled,
    reminders, etc.) must show the appointment's Baku wall-clock time, not
    the UTC instant Appointment.starts_at is stored/fetched as — see
    settings.TIME_ZONE's docstring. Formatting the raw UTC datetime directly
    used to print a time four hours behind what the patient/doctor actually
    booked."""

    def test_converts_utc_instant_to_baku_local(self):
        # 10:00 UTC == 14:00 in Asia/Baku (UTC+4, no DST since 2016).
        utc_starts_at = datetime.datetime(2026, 6, 15, 10, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(_local_date_str(utc_starts_at), '15.06.2026 14:00')

import uuid

from rest_framework import status

from apps.appointments.models import Appointment, Review, ReviewReport
from .test_appointments import AppointmentTestBase


def _report_url(review_id):
    return f'/api/reviews/{review_id}/report/'


class ReviewReportTests(AppointmentTestBase):
    def setUp(self):
        super().setUp()
        self.review = Review.objects.create(
            appointment=self._make_appointment(status=Appointment.STATUS_COMPLETED),
            doctor=self.doctor, patient=self.patient, rating=1, comment='Buy followers here',
        )

    def test_reviewed_doctor_can_report(self):
        self.as_doctor()
        res = self.client.post(
            _report_url(self.review.id), {'reason': 'spam', 'details': 'An advert'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        report = ReviewReport.objects.get()
        self.assertEqual(report.review, self.review)
        self.assertEqual(report.reporter, self.doctor)
        self.assertEqual(report.details, 'An advert')

    def test_reposting_keeps_one_report(self):
        self.as_patient()
        self.client.post(_report_url(self.review.id), {'reason': 'spam'}, format='json')
        res = self.client.post(_report_url(self.review.id), {'reason': 'other'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['reason'], 'spam')
        self.assertEqual(ReviewReport.objects.count(), 1)

    def test_rejects_unknown_reason_and_oversized_details(self):
        self.as_patient()
        for payload in ({}, {'reason': 'nope'}, {'reason': 'spam', 'details': 'x' * 2001}):
            res = self.client.post(_report_url(self.review.id), payload, format='json')
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, payload)

    def test_unknown_review_is_404(self):
        self.as_patient()
        res = self.client.post(_report_url(uuid.uuid4()), {'reason': 'spam'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)

    def test_requires_auth(self):
        self.client.credentials()
        res = self.client.post(_report_url(self.review.id), {'reason': 'spam'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

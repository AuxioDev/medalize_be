from django.urls import path

from . import views

urlpatterns = [
    path('records/', views.MedicalRecordListCreateView.as_view(), name='record-list-create'),
    path('records/<uuid:pk>/', views.MedicalRecordDetailView.as_view(), name='record-detail'),
    path(
        'records/patients/<uuid:patient_id>/summary/',
        views.PatientClinicalSummaryView.as_view(), name='patient-clinical-summary',
    ),
    path(
        'records/patients/<uuid:patient_id>/',
        views.DoctorPatientRecordListView.as_view(), name='doctor-patient-records',
    ),
]

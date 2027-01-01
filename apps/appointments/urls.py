from django.urls import path

from . import views

urlpatterns = [
    # Public doctor endpoints
    path('doctors/', views.DoctorListView.as_view(), name='doctor-list'),
    path('doctors/<uuid:pk>/', views.DoctorDetailView.as_view(), name='doctor-detail'),
    path('doctors/<uuid:pk>/public/', views.PublicDoctorDetailView.as_view(), name='doctor-public-detail'),
    path('doctors/<uuid:pk>/slots/', views.SlotListView.as_view(), name='doctor-slots'),
    # Patient appointment endpoints
    path('appointments/', views.PatientAppointmentListCreateView.as_view(), name='appointment-list-create'),
    path('appointments/<uuid:pk>/', views.PatientAppointmentDetailView.as_view(), name='appointment-detail'),
    path('appointments/<uuid:pk>/reschedule/', views.PatientAppointmentRescheduleView.as_view(), name='appointment-reschedule'),
    path('doctors/<uuid:pk>/next-slot/', views.DoctorNextSlotView.as_view(), name='doctor-next-slot'),
    path('doctors/next-slots/', views.DoctorNextSlotsBatchView.as_view(), name='doctor-next-slots-batch'),
    path('appointments/<uuid:pk>/dispute/', views.AppointmentDisputeView.as_view(), name='appointment-dispute'),
    # Review endpoints
    path('appointments/<uuid:pk>/review/', views.AppointmentReviewView.as_view(), name='appointment-review'),
    path('doctors/<uuid:pk>/reviews/', views.DoctorReviewListView.as_view(), name='doctor-reviews'),
    path('reviews/<uuid:pk>/report/', views.ReviewReportView.as_view(), name='review-report'),
    # Doctor appointment endpoints
    path('doctor/appointments/', views.DoctorAppointmentListView.as_view(), name='doctor-appointment-list'),
    path('doctor/appointments/<uuid:pk>/', views.DoctorAppointmentDetailView.as_view(), name='doctor-appointment-detail'),
    path('doctor/appointments/<uuid:pk>/status/', views.DoctorAppointmentStatusView.as_view(), name='doctor-appointment-status'),
    path('doctor/appointments/<uuid:pk>/notes/', views.DoctorAppointmentNotesView.as_view(), name='doctor-appointment-notes'),
    # Doctor stats
    path('doctor/stats/', views.DoctorStatsView.as_view(), name='doctor-stats'),
    # Waitlist
    path('waitlist/', views.WaitlistView.as_view(), name='waitlist'),
    path('waitlist/<uuid:pk>/', views.WaitlistDetailView.as_view(), name='waitlist-detail'),
    # Favorites
    path('favorites/', views.FavoriteListCreateView.as_view(), name='favorite-list-create'),
    path('favorites/<uuid:doctor_id>/', views.FavoriteDetailView.as_view(), name='favorite-detail'),
]

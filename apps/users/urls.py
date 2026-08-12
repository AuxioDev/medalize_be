from django.urls import path

from .views import (
    AccountDeactivateView,
    AccountDeleteView,
    AvatarUploadView,
    CustomTokenObtainPairView,
    CustomTokenRefreshView,
    DeviceDetailView,
    DeviceListView,
    DeviceRevokeAllView,
    LogoutView,
    MeView,
    PasswordChangeView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    PatientProfileView,
    PhoneChangeConfirmView,
    PhoneChangeRequestView,
    PhoneVerifyConfirmView,
    PhoneVerifyRequestView,
    RegisterView,
    SocialCompleteView,
    SocialLoginView,
)

urlpatterns = [
    path('register/', RegisterView.as_view(), name='auth-register'),
    path('login/', CustomTokenObtainPairView.as_view(), name='auth-login'),
    # Must precede social/<str:provider>/ below — otherwise Django greedily
    # matches "complete" as the provider path segment and this route is
    # never reached (SocialLoginView then 404s it as an unsupported
    # provider).
    path('social/complete/', SocialCompleteView.as_view(), name='auth-social-complete'),
    path('social/<str:provider>/', SocialLoginView.as_view(), name='auth-social-login'),
    path('token/refresh/', CustomTokenRefreshView.as_view(), name='auth-token-refresh'),
    path('logout/', LogoutView.as_view(), name='auth-logout'),
    path('devices/', DeviceListView.as_view(), name='auth-devices'),
    path('devices/revoke-all/', DeviceRevokeAllView.as_view(), name='auth-devices-revoke-all'),
    path('devices/<int:pk>/', DeviceDetailView.as_view(), name='auth-device-detail'),
    path('me/', MeView.as_view(), name='auth-me'),
    path('deactivate/', AccountDeactivateView.as_view(), name='auth-deactivate'),
    path('delete/', AccountDeleteView.as_view(), name='auth-account-delete'),
    path('phone/change/', PhoneChangeRequestView.as_view(), name='auth-phone-change'),
    path('phone/change/confirm/', PhoneChangeConfirmView.as_view(), name='auth-phone-change-confirm'),
    path('phone/verify/', PhoneVerifyRequestView.as_view(), name='auth-phone-verify'),
    path('phone/verify/confirm/', PhoneVerifyConfirmView.as_view(), name='auth-phone-verify-confirm'),
    path('profile/avatar/', AvatarUploadView.as_view(), name='auth-avatar-upload'),
    path('profile/patient/', PatientProfileView.as_view(), name='auth-patient-profile'),
    path('password/change/', PasswordChangeView.as_view(), name='auth-password-change'),
    path('password/reset/', PasswordResetRequestView.as_view(), name='auth-password-reset'),
    path('password/reset/confirm/', PasswordResetConfirmView.as_view(), name='auth-password-reset-confirm'),
]

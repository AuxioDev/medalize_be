from django.contrib import admin

from .models import Appointment, AppointmentDispute, Favorite, Review, ReviewReport


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'doctor', 'patient', 'workplace', 'starts_at', 'status', 'doctor_cancelled_late',
    ]
    list_filter = ['status', 'doctor_cancelled_late']
    search_fields = ['doctor__phone', 'patient__phone']
    ordering = ['-starts_at']


@admin.register(Favorite)
class FavoriteAdmin(admin.ModelAdmin):
    list_display = ['patient', 'doctor', 'created_at']
    search_fields = ['doctor__phone', 'patient__phone']
    ordering = ['-created_at']


@admin.register(AppointmentDispute)
class AppointmentDisputeAdmin(admin.ModelAdmin):
    list_display = ['id', 'appointment', 'filed_by', 'status', 'created_at', 'resolved_at']
    list_filter = ['status']
    search_fields = ['appointment__id', 'filed_by__phone']
    ordering = ['-created_at']


@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ['doctor', 'patient', 'rating', 'needs_manual_review', 'created_at']
    list_filter = ['rating', 'needs_manual_review']
    search_fields = ['doctor__phone', 'patient__phone']
    ordering = ['-created_at']


@admin.register(ReviewReport)
class ReviewReportAdmin(admin.ModelAdmin):
    list_display = ['review', 'reporter', 'reason', 'created_at']
    list_filter = ['reason']
    search_fields = ['reporter__phone', 'review__doctor__phone']
    raw_id_fields = ['review', 'reporter']
    ordering = ['-created_at']

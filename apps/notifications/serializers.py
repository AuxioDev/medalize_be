from rest_framework import serializers

from .models import FCMToken, Notification, NotificationPreference


class FCMTokenSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=500)


class NotificationPreferenceSerializer(serializers.ModelSerializer):
    class Meta:
        model = NotificationPreference
        fields = [
            'push_enabled', 'email_enabled',
            'care_push_enabled', 'messages_push_enabled', 'account_push_enabled',
            'quiet_hours_enabled', 'quiet_hours_start', 'quiet_hours_end',
        ]


class NotificationSerializer(serializers.ModelSerializer):
    appointment_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = Notification
        fields = [
            'id', 'type', 'title', 'message',
            'is_read', 'sent_at', 'appointment_id',
        ]

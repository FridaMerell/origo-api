"""Notification representation serializers."""

from rest_framework import serializers

from accounts.models import Notification


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ["id", "domain", "message", "url", "is_read", "created_at", "sent_by"]
        read_only_fields = ["domain", "message", "url", "created_at", "sent_by"]

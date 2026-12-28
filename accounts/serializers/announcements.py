"""Input for announcements sent to every active user."""

from rest_framework import serializers

from accounts.models import Notification


class AnnouncementSerializer(serializers.Serializer):
    domain = serializers.ChoiceField(choices=Notification.DOMAIN_CHOICES)
    title = serializers.CharField(max_length=100)
    text = serializers.CharField()
    url = serializers.URLField(max_length=500, allow_blank=True, default="")
    send_email = serializers.BooleanField(default=False)

    def validate_text(self, value):
        return value.replace("\r\n", "\n")


class AnnouncementSendSerializer(AnnouncementSerializer):
    # Chosen by the sender per reviewed announcement, so a repeat is recognised.
    key = serializers.CharField(max_length=100)

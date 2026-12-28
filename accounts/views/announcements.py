"""Announcements from Origo to every active user, sent by a superuser."""

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Notification, User
from accounts.serializers import AnnouncementSendSerializer, AnnouncementSerializer
from accounts.tasks import queue_announcement, send_announcement


class IsSuperuser(permissions.BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_superuser)


class AnnouncementView(APIView):
    permission_classes = [IsSuperuser]

    def get(self, request):
        """What the form needs: the possible senders and how many it reaches."""
        return Response(
            {
                "recipient_count": User.objects.filter(is_active=True).count(),
                "senders": [
                    {"value": value, "label": label}
                    for value, label in Notification.DOMAIN_CHOICES
                ],
            }
        )

    def post(self, request):
        """Send to everyone. ``queued`` is false when this ``key`` was already sent."""
        serializer = AnnouncementSendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        queued = queue_announcement(**serializer.validated_data, sent_by_pk=request.user.pk)
        return Response({"queued": queued}, status=status.HTTP_202_ACCEPTED)


class AnnouncementTestView(APIView):
    permission_classes = [IsSuperuser]

    def post(self, request):
        """Send the announcement to the caller only."""
        serializer = AnnouncementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        send_announcement.enqueue(
            **serializer.validated_data,
            sent_by_pk=request.user.pk,
            recipient_pk=request.user.pk,
        )
        return Response({"queued": True}, status=status.HTTP_202_ACCEPTED)

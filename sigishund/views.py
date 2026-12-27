from rest_framework import mixins, permissions, status, viewsets
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from origo.pagination import StandardPagination
from sigishund import daily
from sigishund.models import Nickname, SiggePhoto
from sigishund.serializers import NicknameSerializer, SiggePhotoSerializer


class _OwnerDeletes:
    """Every signed-in user may list and add; only whoever added a row may delete it."""

    owner_field = None

    def get_object(self):
        obj = super().get_object()
        if self.action == "destroy" and getattr(obj, f"{self.owner_field}_id") != self.request.user.pk:
            raise PermissionDenied("Only whoever added this may delete it.")
        return obj


class SiggePhotoViewSet(
    _OwnerDeletes,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = SiggePhotoSerializer
    pagination_class = StandardPagination
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]
    queryset = SiggePhoto.objects.select_related("uploaded_by")
    owner_field = "uploaded_by"

    def perform_create(self, serializer):
        serializer.save(uploaded_by=self.request.user)


class NicknameViewSet(
    _OwnerDeletes,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = NicknameSerializer
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]
    queryset = Nickname.objects.all()
    owner_field = "added_by"

    def perform_create(self, serializer):
        serializer.save(added_by=self.request.user)


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def photo_of_the_day(request):
    """The day's photo and the nickname of its day; 404 before the first is picked."""
    photo = daily.current_photo()
    if photo is None:
        return Response(status=status.HTTP_404_NOT_FOUND)
    return Response({
        "photo": SiggePhotoSerializer(photo).data,
        "nickname": daily.nickname_for(photo.last_featured_on),
    })

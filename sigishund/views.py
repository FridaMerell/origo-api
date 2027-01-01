from django.db.models import CharField, F, Value
from django.db.models.functions import MD5, Cast, Concat
from rest_framework import mixins, permissions, status, viewsets
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from origo.pagination import StandardPagination
from sigishund import daily
from sigishund.models import Nickname, SiggePhoto
from sigishund.serializers import NicknameSerializer, SiggePhotoDateSerializer, SiggePhotoSerializer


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
    # Startsidan är publik: bilderna går att läsa utan inloggning, men inte att lägga till eller ta bort.
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]
    queryset = SiggePhoto.objects.select_related("uploaded_by")
    owner_field = "uploaded_by"

    def get_queryset(self):
        """``?ordning=slump`` gives a random selection without the day's photo, for the start page.
        Med ``&fro=<tal>`` är ordningen densamma på varje sida, så att sidan kan hämta fler bilder
        när man rullar utan att någon kommer två gånger; utan frö slumpas den på nytt varje gång."""
        queryset = super().get_queryset()
        if self.action == "list" and self.request.query_params.get("ordning") == "slump":
            today = daily.current_photo()
            if today is not None:
                queryset = queryset.exclude(pk=today.pk)
            seed = self.request.query_params.get("fro", "")
            if seed.isdigit() and len(seed) <= 12:
                # En hash av id och frö: slumpmässig ordning som går att upprepa.
                key = MD5(Concat(Cast("pk", CharField()), Value(f":{seed}"), output_field=CharField()))
                queryset = queryset.order_by(key, "pk")
            else:
                queryset = queryset.order_by("?")
        elif self.action == "list" and self.request.query_params.get("ordning") == "tid":
            # Tidslinjen: äldst först, bilder utan datum sist.
            queryset = queryset.order_by(F("taken_on").asc(nulls_last=True), "pk")
        return queryset

    def perform_create(self, serializer):
        serializer.save(uploaded_by=self.request.user)

    def partial_update(self, request, *args, **kwargs):
        """PATCH ändrar bara dagen bilden togs; vilken inloggad som helst kan sätta den.
        Svaret är hela bilden, som i listan."""
        photo = self.get_object()
        serializer = SiggePhotoDateSerializer(photo, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(SiggePhotoSerializer(photo, context=self.get_serializer_context()).data)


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
@permission_classes([permissions.AllowAny])
def photo_of_the_day(request):
    """The day's photo and the nickname of its day; 404 before the first is picked.

    Bilden går att läsa utan inloggning; smeknamnet skickas bara till inloggade.
    """
    photo = daily.current_photo()
    if photo is None:
        return Response(status=status.HTTP_404_NOT_FOUND)
    body = {"photo": SiggePhotoSerializer(photo, context={"request": request}).data}
    if request.user.is_authenticated:
        body["nickname"] = daily.nickname_for(photo.last_featured_on)
    return Response(body)

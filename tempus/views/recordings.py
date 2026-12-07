"""Sound recording views."""
from django.db import transaction
from django_filters.rest_framework import BooleanFilter, FilterSet
from rest_framework import permissions, status, viewsets
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from origo.pagination import StandardPagination
from tempus.models import Recording
from tempus.serializers import ObservationSerializer, RecordingSerializer

from .checklists import save_new_observation


class RecordingFilter(FilterSet):
    # has_species=false lists the recordings that are still unidentified.
    has_species = BooleanFilter(field_name="species", lookup_expr="isnull", exclude=True)
    # mine=true lists only the signed-in user's own recordings.
    mine = BooleanFilter(method="filter_mine")

    class Meta:
        model = Recording
        fields = ["species", "observation"]

    def filter_mine(self, queryset, name, value):
        return queryset.filter(user=self.request.user) if value else queryset


class RecordingViewSet(viewsets.ModelViewSet):
    serializer_class = RecordingSerializer
    pagination_class = StandardPagination
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [permissions.IsAuthenticated]
    filterset_class = RecordingFilter

    def get_queryset(self):
        # Every signed-in user may listen to every recording.
        return Recording.objects.select_related("species", "user")

    def get_object(self):
        # Only the uploader may identify, link or delete a recording. A 403 rather
        # than a 404, so a caller can tell "not yours" from "already gone".
        recording = super().get_object()
        if self.action != "retrieve" and recording.user_id != self.request.user.pk:
            raise PermissionDenied("Only the uploader may change this recording.")
        return recording

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=True, methods=["post"], url_path="observation")
    def create_observation(self, request, pk=None):
        """Create an observation of the recording's species and link the recording to it."""
        recording = self.get_object()
        if recording.species_id is None:
            raise ValidationError({"species": "Identify the recording's species first."})
        if recording.observation_id is not None:
            raise ValidationError({"observation": "The recording already has an observation."})
        data = request.data.copy()
        data["species"] = str(recording.species_id)
        serializer = ObservationSerializer(data=data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            recording.observation = save_new_observation(serializer, user=request.user)
            recording.save(update_fields=["observation"])
        return Response(self.get_serializer(recording).data, status=status.HTTP_201_CREATED)

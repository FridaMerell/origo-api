"""Route planning views."""

import logging
from datetime import date, timedelta
from http.client import HTTPResponse
from re import split
import re

from django.http.request import HttpRequest
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from tempus import tasks
from tempus.serializers import (
    RouteSerializer,
    RouteStopSerializer,
    RouteSuggestionRunSerializer,
    InterestingSpotsQuerySerializer,
    SuggestedStopsQuerySerializer,
)
from tempus.models import Phenogram, Route, RouteStop, RouteSuggestionRun, Species
from tempus.services import artdatabanken, route_planner

logger = logging.getLogger(__name__)

def _is_true(value):
    """Truthiness for a query-string flag (``?sync=true``, ``?refresh=1``)."""
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class RouteViewSet(viewsets.ModelViewSet):
    serializer_class = RouteSerializer
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ["planned_date"]

    def get_queryset(self):
        return Route.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    # A succeeded run with identical params younger than this is reused instead
    # of recomputing (unless the caller passes ?refresh=true).
    SUGGESTION_TTL = timedelta(hours=6)

    @action(detail=True, methods=["get", "post"], url_path="suggested-stops")
    def suggested_stops(self, request, pk=None):
        """The route's rest-stop suggestions - species variety and rarity along
        the corridor, never raw report volume (Artdatabanken observation API).

        ``suggest_rest_stops`` makes dozens of rate-limited API calls, so it
        runs in a background task:

        * ``POST`` starts (or reuses) a computation and returns ``202`` with the
          run ``status``. Params (all optional): ``taxon_id``, ``since_days``,
          ``notable_days``, ``max_detour_m``, ``num_stops``, ``edge_buffer_m``
          (skip stops near either end of the route), ``min_gap_m`` (minimum
          spacing between stops). ``?refresh=true`` forces a recompute even if a
          fresh result exists.
        * ``GET`` returns the current run - poll it for ``status`` and, once
          ``succeeded``, ``result``. ``404`` until the first ``POST``.
          ``?sync=true`` computes inline and returns the stops directly, without
          persisting - for debugging only; it can take minutes and may time out.
        """
        route = self.get_object()

        if request.method == "GET" and _is_true(request.query_params.get("sync")):
            return self._suggested_stops_sync(request, route)

        run = RouteSuggestionRun.objects.filter(route=route).first()

        if request.method == "GET":
            if run is None:
                return Response(
                    {
                        "detail": "No suggestion run for this route yet; POST to start one."
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )
            tasks.fail_if_hung(run)
            return Response(RouteSuggestionRunSerializer(run).data)

        # POST - start or reuse a run.
        if not route.geometry:
            raise ValidationError({"geometry": "This route has no geometry."})

        params = SuggestedStopsQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        wanted = dict(params.validated_data)

        fresh_cutoff = timezone.now() - self.SUGGESTION_TTL
        if (
            run is not None
            and not _is_true(request.query_params.get("refresh"))
            and run.status == RouteSuggestionRun.SUCCEEDED
            and run.params == wanted
            and run.finished_at is not None
            and run.finished_at >= fresh_cutoff
        ):
            return Response(RouteSuggestionRunSerializer(run).data)

        try:
            run, _ = RouteSuggestionRun.objects.update_or_create(
                route=route,
                defaults={
                    "params": wanted,
                    "status": RouteSuggestionRun.PENDING,
                    "result": [],
                    "error": "",
                    "started_at": None,
                    "finished_at": None,
                },
            )
            tasks.compute_route_suggestions.enqueue(str(route.pk))
        except Exception as exc:
            logger.exception("Could not start rest-stop suggestions for route %s", route.pk)
            return Response(
                {"detail": f"Kunde inte starta sökningen: {type(exc).__name__}: {exc}"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(
            RouteSuggestionRunSerializer(run).data, status=status.HTTP_202_ACCEPTED
        )

    def _suggested_stops_sync(self, request, route):
        if not route.geometry:
            raise ValidationError({"geometry": "This route has no geometry."})
        params = SuggestedStopsQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        try:
            stops = route_planner.suggest_rest_stops(
                route.geometry, route.corridor_metres, **params.validated_data
            )
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})
        except artdatabanken.ArtdatabankenConfigurationError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )
        except artdatabanken.ArtdatabankenAPIError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({"route": route.pk, "count": len(stops), "stops": stops})


class RouteStopViewSet(viewsets.ModelViewSet):
    serializer_class = RouteStopSerializer
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ["route"]

    def get_queryset(self):
        return RouteStop.objects.filter(route__user=self.request.user).select_related(
            "route"
        )


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def interesting_spots(request):
    """Return notable named observation sites around a map position."""
    params = InterestingSpotsQuerySerializer(data=request.query_params)
    params.is_valid(raise_exception=True)
    values = params.validated_data
    try:
        spots = route_planner.suggest_interesting_spots(**values)
    except artdatabanken.ArtdatabankenConfigurationError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except artdatabanken.ArtdatabankenAPIError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({
        "point": {
            "type": "Point",
            "coordinates": [values["longitude"], values["latitude"]],
        },
        "radius_m": values["radius_m"],
        "count": len(spots),
        "spots": spots,
    })


def exploration_view(request: HttpRequest):
    user = request.user
    # lat = request.POST.get('lat')
    # lon = request.POST.get('lon')
    biotopes = split(",", request.POST.get("biotopes"))
    landscape = split(",", request.POST.get("landscape"))
    taxa_under = request.POST.get("taxa")

    day_of_year = date.today().timetuple().tm_yday
    in_season_phenograms = Phenogram.objects.filter(
        geo_area=None, start_day_of_year__gt=day_of_year,
        end_day_of_year__st=day_of_year
    )

    return HTTPResponse(status=200)

"""App-agnostic endpoints for historical maps (Riksarkivet) and heritage
sites (K-samsök). Any signed-in user may read them; nothing is stored."""

import math
from typing import Any, Callable

from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from django.http import HttpResponse

from origo.services import (
    isof,
    ksamsok,
    kyrkor,
    lantmateriet_kartblad,
    lantmateriet_ortofoto,
    raa_lamningar,
    riksarkivet,
)
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    ExternalServiceTooLargeError,
)


def _parse_bbox(request) -> tuple[float, float, float, float]:
    raw_bbox = request.query_params.get("bbox", "")
    try:
        bbox = tuple(float(value) for value in raw_bbox.split(","))
    except ValueError:
        bbox = ()
    if len(bbox) != 4 or not all(math.isfinite(value) for value in bbox):
        raise ValidationError(
            {"detail": "bbox must be four finite WGS 84 values: minLon,minLat,maxLon,maxLat."}
        )
    min_lon, min_lat, max_lon, max_lat = bbox
    if not (-180 <= min_lon < max_lon <= 180 and -90 <= min_lat < max_lat <= 90):
        raise ValidationError({"detail": "bbox is outside WGS 84 bounds or has invalid order."})
    return bbox


def _error_response(exc: Exception) -> Response:
    """The HTTP answer for a client's configuration or service error."""
    if isinstance(exc, ExternalServiceConfigurationError):
        return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if isinstance(exc, ExternalServiceTooLargeError):
        return Response({"detail": str(exc)}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
    if isinstance(exc, ExternalServiceRateLimitedError):
        response = Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        if exc.retry_after is not None:
            response["Retry-After"] = str(exc.retry_after)
        return response
    return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


def _external(call: Callable[[], Any], not_found: str | None = None) -> Response:
    """Run a client call and translate its errors into HTTP answers."""
    try:
        result = call()
    except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
        return _error_response(exc)
    if result is None and not_found:
        return Response({"detail": not_found}, status=status.HTTP_404_NOT_FOUND)
    return Response(result)


class _AreaView(APIView):
    """Every area lookup costs several calls to the source: throttle per user."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "historical-areas"


class _ItemView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "historical-items"


class HistoricalPlacesView(_AreaView):
    """GET ?bbox=minLon,minLat,maxLon,maxLat: settlements with their map sheets."""

    def get(self, request):
        bbox = _parse_bbox(request)
        return _external(lambda: {"bbox": list(bbox), "places": riksarkivet.places_in_bbox(bbox)})


class HistoricalPlaceView(_ItemView):
    """GET one settlement with sheets, alternative names, spellings and events."""

    def get(self, request, place_id: str):
        return _external(lambda: riksarkivet.place(place_id), "No such historical place.")


class HistoricalMapSheetView(_ItemView):
    """GET a map sheet's size, IIIF link and whether its images are open."""

    def get(self, request, image_id: str):
        return _external(lambda: riksarkivet.sheet(image_id), "No such map sheet.")


class HeritageSitesView(_AreaView):
    """GET ?bbox=minLon,minLat,maxLon,maxLat: remains and listed buildings."""

    def get(self, request):
        bbox = _parse_bbox(request)
        return _external(lambda: {"bbox": list(bbox), "sites": ksamsok.sites_in_bbox(bbox)})


class HistoricalOrthophotoTileView(APIView):
    """GET one 512 px JPEG tile of Lantmäteriet's historical orthophotos.
    A whole map view loads many tiles at once, hence a scope of its own."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "historical-tiles"

    def get(self, request, layer: str, z: int, x: int, y: int):
        try:
            data = lantmateriet_ortofoto.tile(layer, z, x, y)
        except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
            return _error_response(exc)
        if data is None:
            return Response({"detail": "No such orthophoto tile."}, status=status.HTTP_404_NOT_FOUND)
        response = HttpResponse(data, content_type="image/jpeg")
        # The photos never change; the browser may keep a tile for a month.
        response["Cache-Control"] = "private, max-age=2592000, immutable"
        return response


class HistoricalSheetTileView(APIView):
    """GET one 512 px PNG tile of Häradsekonomiska or Ekonomiska kartan, cut
    from the sheets that are prepared; transparent where none is."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "historical-tiles"

    def get(self, request, series: str, z: int, x: int, y: int):
        try:
            result = lantmateriet_kartblad.tile(series, z, x, y)
        except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
            return _error_response(exc)
        if result is None:
            return Response({"detail": "No such map sheet tile."}, status=status.HTTP_404_NOT_FOUND)
        data, complete = result
        response = HttpResponse(data, content_type="image/png")
        # A tile still waiting for a sheet must be asked for again once the
        # sheet is prepared; a complete one never changes.
        response["Cache-Control"] = "private, max-age=2592000, immutable" if complete else "no-store"
        return response


class HistoricalSheetStatusView(_AreaView):
    """GET ?bbox=...: how many of the view's sheets of a series are ready;
    the missing ones are queued for preparation."""

    def get(self, request, series: str):
        bbox = _parse_bbox(request)
        try:
            body = lantmateriet_kartblad.view_status(series, bbox)
        except lantmateriet_kartblad.SheetIndexNotReadyError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
            return _error_response(exc)
        return Response(body)


def _parse_point(request) -> tuple[float, float]:
    try:
        lon = float(request.query_params.get("lon", ""))
        lat = float(request.query_params.get("lat", ""))
    except ValueError:
        raise ValidationError({"detail": "lon and lat must be numbers."})
    if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValidationError({"detail": "lon and lat are outside WGS 84 bounds."})
    return lon, lat


class HistoricalOrthophotoLayersView(_AreaView):
    """GET ?lon=&lat=: the orthophoto layers with photos around the point."""

    def get(self, request):
        lon, lat = _parse_point(request)
        return _external(lambda: {"layers": lantmateriet_ortofoto.layers_at(lon, lat)})


def _parse_point_and_page(request) -> tuple[float, float, int]:
    lon, lat = _parse_point(request)
    try:
        page = int(request.query_params.get("page", "1"))
    except ValueError:
        raise ValidationError({"detail": "page must be a whole number."})
    if not 1 <= page <= ksamsok.MAX_PHOTO_PAGE:
        raise ValidationError({"detail": f"page must be between 1 and {ksamsok.MAX_PHOTO_PAGE}."})
    return lon, lat, page


class HeritagePhotosView(_AreaView):
    """GET ?lon=&lat=&page=&tag=&quick=1: one page of photos from the parish
    at the point, optionally only those with one subject word; with quick,
    the first page at once while the parish is not yet cached."""

    def get(self, request):
        lon, lat, page = _parse_point_and_page(request)
        tag = request.query_params.get("tag", "").strip()[:100] or None
        quick = request.query_params.get("quick") == "1"
        return _external(lambda: ksamsok.parish_photos(lon, lat, page, tag, quick))


def _addition(name: str, fetch) -> dict:
    # An addition to K-samsök's site: shown without it, with the source's own
    # error, when that source cannot answer.
    try:
        return {name: fetch(), f"{name}_error": None}
    except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
        return {name: None, f"{name}_error": str(exc)}


class PlaceFolkloreView(_AreaView):
    """GET ?lon=&lat=&name=: Isof's archive cards for the settlement with
    this name (``names``) and Sägenkartan's legends (``legends``) from the
    parish at the point. Each source answers or carries its own error."""

    def get(self, request):
        lon, lat = _parse_point(request)
        name = request.query_params.get("name", "").strip()[:100]

        def folklore():
            place = ksamsok.parish_at(lon, lat)
            if place is None:
                return {"parish": None, "names": [], "names_error": None, "legends": [], "legends_error": None}
            parish = place["parish"]
            return {
                "parish": parish,
                **_addition("names", lambda: isof.place_names(parish, name, lon, lat)["names"]),
                **_addition("legends", lambda: isof.legends(parish, lon, lat)["legends"]),
            }

        return _external(folklore)


class HeritageSiteView(_ItemView):
    """GET one remain (lamning/<uuid>) or building (bbr/<digits>) with
    descriptions; a remain also carries RAÄ's register facts (``raa``), a
    church Svenska kyrkan's (``church``) and, when the remains register has
    the church too, that remain's facts (``raa``) and texts (``remain``)."""

    def get(self, request, kind: str, key: str):
        def site_with_facts():
            site = ksamsok.site(f"{kind}/{key}")
            if site is None:
                return None
            if site["kind"] == "remain":
                return {**site, **_addition("raa", lambda: raa_lamningar.remain_facts(key, site["lon"], site["lat"]))}
            if site["kind"] != "church":
                return site
            site = {**site, **_addition("church", lambda: kyrkor.church_facts(key, site["name"], site["lon"], site["lat"]))}
            pairing = _addition("remain", lambda: ksamsok.church_remain(site))
            remain = pairing["remain"]
            if remain is None:
                return {**site, **pairing}
            uuid = remain["id"].split("/", 1)[1]
            return {
                **site,
                **_addition("raa", lambda: raa_lamningar.remain_facts(uuid, remain["lon"], remain["lat"])),
                **_addition("remain", lambda: (ksamsok.site(remain["id"]) or {}).get("description") or []),
            }

        return _external(site_with_facts, "No such heritage site.")

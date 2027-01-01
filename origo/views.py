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
    runor,
    wikidata,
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
    response = Response(result)
    # Ett svar där en av källorna inte svarade (``<namn>_error``) är ofullständigt
    # och får inte sparas; nästa hämtning kan få med den.
    if isinstance(result, dict) and any(key.endswith("_error") and value for key, value in result.items()):
        response["Cache-Control"] = "no-store"
    return response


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


class RuneImagesView(_ItemView):
    """GET ?page=: one page of a runic inscription's pictures (Runor gives
    them all at once; Sö 101 has 214)."""

    def get(self, request, inscription_id: str):
        try:
            page = int(request.query_params.get("page", "1"))
        except ValueError:
            raise ValidationError({"detail": "page must be a whole number."})
        if page < 1:
            raise ValidationError({"detail": "page must be 1 or more."})
        return _external(lambda: runor.images_page(inscription_id, page), "No such inscription.")


class HistoricalMapSheetView(_ItemView):
    """GET a map sheet's size, IIIF link and whether its images are open."""

    def get(self, request, image_id: str):
        return _external(lambda: riksarkivet.sheet(image_id), "No such map sheet.")


class HeritageSitesView(_AreaView):
    """GET ?bbox=minLon,minLat,maxLon,maxLat: remains and listed buildings."""

    def get(self, request):
        bbox = _parse_bbox(request)
        return _external(lambda: {"bbox": list(bbox), "sites": ksamsok.sites_in_bbox(bbox)})


class ManorsView(_AreaView):
    """GET ?bbox=minLon,minLat,maxLon,maxLat: manors from Wikidata, without
    those that are already on the map as a listed building."""

    def get(self, request):
        bbox = _parse_bbox(request)

        def manors():
            # A listed manor names its BBR facility; K-samsök gives each
            # building its facility. The tiles are cached, so this is cheap.
            listed = set()
            for site in ksamsok.sites_in_bbox(bbox):
                listed.add(site["id"])
                listed.update(site.get("part_of", []))
            return {
                "bbox": list(bbox),
                "manors": [m for m in wikidata.manors_in_bbox(bbox) if not listed.intersection(m["same_as"])],
            }

        return _external(manors)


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


def _parse_year(request) -> int | None:
    """?year=: the year a map series is shown as; none means each sheet's
    oldest edition."""
    raw = request.query_params.get("year", "")
    if not raw:
        return None
    if not raw.isdigit() or not 1000 <= int(raw) <= 2100:
        raise ValidationError({"detail": "year must be a four-digit year."})
    return int(raw)


class HistoricalSheetTileView(APIView):
    """GET ?year=: one 512 px WebP tile of a historical map series, read from
    the tiles stored when its sheets were prepared; transparent where none is.
    Nothing is fetched or drawn from the scans here."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "historical-tiles"

    def get(self, request, series: str, z: int, x: int, y: int):
        year = _parse_year(request)
        try:
            result = lantmateriet_kartblad.tile(series, year, z, x, y)
        except (ExternalServiceConfigurationError, ExternalServiceError) as exc:
            return _error_response(exc)
        if result is None:
            return Response({"detail": "No such map sheet tile."}, status=status.HTTP_404_NOT_FOUND)
        data, complete = result
        response = HttpResponse(data, content_type="image/webp")
        # A tile still waiting for a sheet must be asked for again once the
        # sheet is prepared; a complete one never changes.
        response["Cache-Control"] = "private, max-age=2592000, immutable" if complete else "no-store"
        return response


class HistoricalSheetStatusView(APIView):
    """GET ?bbox=...&year=: the state of the sheets the view shows of a
    series. Queues the ones not stored yet, when the view is zoomed in
    enough; around the houses they are preloaded. Reads only the volume and
    the cache, at every pan: a scope of its own, not the external sources'."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "historical-status"

    def get(self, request, series: str):
        bbox = _parse_bbox(request)
        year = _parse_year(request)
        try:
            body = lantmateriet_kartblad.view_status(series, bbox, year)
        except lantmateriet_kartblad.SheetIndexNotReadyError as exc:
            # code tells the map the index is being read, not that it is broken.
            return Response({"detail": str(exc), "code": "indexing"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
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
    this name in the parish at the point (``names``). The parish's legends
    are points of their own on the map (LegendParishesView)."""

    def get(self, request):
        lon, lat = _parse_point(request)
        name = request.query_params.get("name", "").strip()[:100]

        def folklore():
            place = ksamsok.parish_at(lon, lat)
            if place is None:
                return {"parish": None, "names": [], "names_error": None}
            parish = place["parish"]
            return {"parish": parish, **_addition("names", lambda: isof.place_names(parish, name, lon, lat)["names"])}

        return _external(folklore)


class LegendParishesView(_AreaView):
    """GET ?bbox=minLon,minLat,maxLon,maxLat: the parishes with legends in
    Sägenkartan, one map point each at the parish's centre."""

    def get(self, request):
        bbox = _parse_bbox(request)
        return _external(lambda: {"bbox": list(bbox), "parishes": isof.legend_parishes_in_bbox(bbox)})


class HeritageSiteView(_ItemView):
    """GET one remain (lamning/<uuid>), building (bbr/<digits>), runic
    inscription (srdb/<uuid>) or manor (wikidata/Q<digits>) with
    descriptions; a remain also carries RAÄ's register facts (``raa``) and,
    with inscriptions, is a rune remain with Runor's ``runes``; a
    church Svenska kyrkan's (``church``) and, when the remains register has
    the church too, that remain's facts (``raa``) and texts (``remain``)."""

    def get(self, request, kind: str, key: str):
        if kind == "wikidata":
            return _external(lambda: wikidata.manor(key), "No such heritage site.")
        if kind == "isof":
            return _external(lambda: isof.parish_legends(key), "No such heritage site.")

        def site_with_facts():
            site = ksamsok.site(f"{kind}/{key}")
            if site is None:
                return None
            if site["kind"] == "rune":
                # An inscription with no remain on the map.
                return {**site, **_addition("runes", lambda: runor.inscriptions([site["uri"]], site["lon"], site["lat"]))}
            if site["kind"] == "remain":
                site = {**site, **_addition("raa", lambda: raa_lamningar.remain_facts(key, site["lon"], site["lat"]))}
                found = _addition("runes", lambda: ksamsok.remain_inscriptions(site))
                inscribed = found["runes"] or []
                if not inscribed and not found["runes_error"]:
                    return site
                # A rune remain, as the map shows it.
                return {
                    **site,
                    "kind": "rune",
                    **(
                        _addition("runes", lambda: runor.inscriptions([i["uri"] for i in inscribed], site["lon"], site["lat"]))
                        if inscribed else found
                    ),
                }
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

"""Client for Riksarkivet: historical settlements (TORA) and their map sheets.

TORA (Topografiskt register på Riksarkivet) is a register of ~25 700 historical
settlements, each with a SWEREF 99 TM coordinate, and of the old map sheets
those coordinates were read from. It is served by EntryScape's Solr search
(https://tora.entryscape.net/store/search), which has no spatial filter. The
coordinates are stored as text with a decimal comma ("6592933,9276"), so an
area is searched by prefix: every place whose northing starts with one of the
1 km prefixes of a 10 km cell AND whose easting starts with one of that cell's
1 km prefixes. A prefix can also match another literal on the entry (an
identifier, say), so every hit is then checked against the cell exactly.

The map sheets themselves are images in Riksarkivet's IIIF Image API v3
(https://lbiiif.riksarkivet.se/v3/arkis!<image id>). They are not
georeferenced: only the settlements are placed. Some volumes answer 401 on
every image even though their ``info.json`` is public, so a sheet reports
whether its images can be shown.

Riksarkivet's terms: no key; metadata CC0, images mostly public domain mark.
Data is cached in the persistent ``geodata`` cache, so a settled area is not
asked for again.
"""

from concurrent.futures import ThreadPoolExecutor
import math
import re
from typing import Any, Callable

from django.conf import settings
from django.db import connections

from origo.services import geo
from origo.services.caching import cache_singleflight
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    ExternalServiceTooLargeError,
    raise_for_status,
)

TORA = "https://data.riksarkivet.se/tora/"
TORA_SCHEMA = TORA + "schema/"
STORE = "https://tora.entryscape.net/store/"
DCTERMS = "http://purl.org/dc/terms/"
SKOS_PREF_LABEL = "http://www.w3.org/2004/02/skos/core#prefLabel"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"

# EntryScape's context for each kind of TORA entry.
PLACES_CONTEXT = "61"
COORDINATE_SOURCES_CONTEXT = "55"
ALTERNATIVE_NAMES_CONTEXT = "27"
NAME_EVIDENCE_CONTEXT = "73"
RECORDED_EVENTS_CONTEXT = "9"

# Solr field for dcterms:references, the link from a source, name or event
# to its place.
REFERENCES_FIELD = "metadata.predicate.uri.ac99d93f"

CELL_METRES = 10_000
PAGE_SIZE = 100
REFERENCES_BATCH = 80
IMAGE_ID = re.compile(r"^[A-Z]?\d{7,8}_\d{5}$")
PLACE_ID = re.compile(r"^\d{1,9}$")


class RiksarkivetConfigurationError(ExternalServiceConfigurationError):
    """Raised when the Riksarkivet integration has no endpoints configured."""


class RiksarkivetAPIError(ExternalServiceError):
    """Raised when Riksarkivet cannot serve a complete, valid answer."""


class RiksarkivetRateLimitedError(RiksarkivetAPIError, ExternalServiceRateLimitedError):
    """Raised when Riksarkivet throttles requests (HTTP 429)."""


class RiksarkivetTooLargeError(RiksarkivetAPIError, ExternalServiceTooLargeError):
    """Raised when an area spans more cells than the safety limit."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "RIKSARKIVET", {}) or {}
    if not config.get("SEARCH_URL") or not config.get("IIIF_URL"):
        raise RiksarkivetConfigurationError("Riksarkivet is not configured.")
    return config


def _cache_seconds(config: dict[str, Any]) -> int:
    return int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 30))


def _get(url: str, config: dict[str, Any], *, params: dict | None = None, stream: bool = False):
    import requests

    try:
        return requests.get(
            url,
            params=params,
            headers={"User-Agent": config.get("USER_AGENT", "origo")},
            timeout=float(config.get("TIMEOUT", 30)),
            stream=stream,
        )
    except requests.RequestException as exc:
        raise RiksarkivetAPIError("Could not reach Riksarkivet.") from exc


def _search(query: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Every entry matching a Solr query, all pages, up to ``MAX_PAGES``."""
    entries: list[dict[str, Any]] = []
    offset = 0
    max_pages = int(config.get("MAX_PAGES", 50))
    while True:
        if offset >= max_pages * PAGE_SIZE:
            raise RiksarkivetAPIError(f"Riksarkivet TORA matched more than {max_pages} pages.")
        response = _get(
            config["SEARCH_URL"],
            config,
            params={"type": "solr", "query": query, "limit": PAGE_SIZE, "offset": offset},
        )
        raise_for_status(
            response,
            "Riksarkivet TORA",
            error=RiksarkivetAPIError,
            rate_limited_error=RiksarkivetRateLimitedError,
        )
        try:
            payload = response.json()
            children = payload["resource"]["children"]
            total = int(payload["results"])
        except (ValueError, KeyError, TypeError) as exc:
            raise RiksarkivetAPIError("Riksarkivet TORA returned an unreadable answer.") from exc
        entries.extend(children)
        offset += PAGE_SIZE
        if not children or offset >= total:
            return entries


def _escape(uri: str) -> str:
    return uri.replace(":", "\\:")


def _subject(entry: dict[str, Any]) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """The entry's main subject and its predicates.

    An entry's metadata can describe more than one node; the main one is the
    node typed with an ``rdf:type``.
    """
    metadata = entry.get("metadata") or {}
    for subject, predicates in metadata.items():
        if RDF_TYPE in predicates:
            return subject, predicates
    return "", {}


def _literal(predicates: dict, predicate: str) -> str | None:
    for value in predicates.get(predicate, []):
        if value.get("type") == "literal":
            return value.get("value")
    return None


def _literals(predicates: dict, predicate: str) -> list[str]:
    return [v["value"] for v in predicates.get(predicate, []) if v.get("type") == "literal"]


def _uri(predicates: dict, predicate: str) -> str | None:
    for value in predicates.get(predicate, []):
        if value.get("type") == "uri":
            return value.get("value")
    return None


def _last_segment(uri: str | None) -> str | None:
    return uri.rstrip("/").rsplit("/", 1)[-1] if uri else None


def _number(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        return float(text.replace(",", ".").strip())
    except ValueError:
        return None


def _year(text: str | None) -> int | None:
    match = re.search(r"\d{3,4}", text or "")
    return int(match.group()) if match else None


def _place(entry: dict[str, Any]) -> dict[str, Any] | None:
    """A settlement from its TORA entry, or None without a usable coordinate."""
    subject, predicates = _subject(entry)
    northing = _number(_literal(predicates, TORA_SCHEMA + "sweref99_n"))
    easting = _number(_literal(predicates, TORA_SCHEMA + "sweref99_e"))
    if not subject.startswith(TORA) or northing is None or easting is None:
        return None
    lon, lat = geo.sweref99tm_to_wgs84(easting, northing)
    return {
        "id": _last_segment(subject),
        "uri": subject,
        "name": _literal(predicates, SKOS_PREF_LABEL),
        "kind": _last_segment(_uri(predicates, RDF_TYPE)),
        "lon": round(lon, 6),
        "lat": round(lat, 6),
        "easting": easting,
        "northing": northing,
        "accuracy": _last_segment(_uri(predicates, DCTERMS + "coverage")),
        "maps": [],
    }


def _image_id(predicates: dict) -> str | None:
    for value in _literals(predicates, DCTERMS + "source"):
        if IMAGE_ID.match(value.strip()):
            return value.strip()
    return None


def _sheet_links(image_id: str, config: dict[str, Any]) -> dict[str, str]:
    return {
        "iiif_url": f"{config['IIIF_URL'].rstrip('/')}/arkis!{image_id}",
        "viewer_url": f"{config['VIEWER_URL'].rstrip('/')}/{image_id}",
    }


def _referencing(context: str, place_uris: list[str], config: dict[str, Any]) -> list[dict]:
    """Entries in ``context`` that reference any of ``place_uris``, batched."""
    entries: list[dict[str, Any]] = []
    for start in range(0, len(place_uris), REFERENCES_BATCH):
        batch = " OR ".join(_escape(uri) for uri in place_uris[start:start + REFERENCES_BATCH])
        entries.extend(
            _search(
                f"context:{_escape(STORE + context)} AND public:true AND {REFERENCES_FIELD}:({batch})",
                config,
            )
        )
    return entries


def _attach_maps(places: list[dict[str, Any]], config: dict[str, Any]) -> None:
    """Add each place's map sheets (the coordinate sources it was read from)."""
    by_uri = {place["uri"]: place for place in places}
    for entry in _referencing(COORDINATE_SOURCES_CONTEXT, list(by_uri), config):
        _subject_uri, predicates = _subject(entry)
        place = by_uri.get(_uri(predicates, DCTERMS + "references"))
        image_id = _image_id(predicates)
        if place is None or image_id is None:
            continue
        place["maps"].append(
            {
                "image_id": image_id,
                "title": _literal(predicates, DCTERMS + "title"),
                "year": _year(_literal(predicates, DCTERMS + "date")),
                **_sheet_links(image_id, config),
            }
        )
    for place in places:
        place["maps"].sort(key=lambda sheet: (sheet["year"] is None, sheet["year"] or 0))


def _cell_query(cell_north: int, cell_east: int) -> str:
    """Places whose coordinates start with one of the cell's 1 km prefixes."""
    northings = " OR ".join(f"{cell_north * 10 + i}*" for i in range(10))
    eastings = " OR ".join(f"{cell_east * 10 + i}*" for i in range(10))
    return (
        f"rdfType:{_escape(TORA_SCHEMA + 'HistoricalSettlementUnit')} AND public:true"
        f" AND metadata.object.literal:({northings})"
        f" AND metadata.object.literal:({eastings})"
    )


def _fetch_cell(cell_north: int, cell_east: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    north_min, east_min = cell_north * CELL_METRES, cell_east * CELL_METRES
    places = []
    seen: set[str] = set()
    for entry in _search(_cell_query(cell_north, cell_east), config):
        place = _place(entry)
        if (
            place is None
            or place["uri"] in seen
            or not north_min <= place["northing"] < north_min + CELL_METRES
            or not east_min <= place["easting"] < east_min + CELL_METRES
        ):
            continue
        seen.add(place["uri"])
        places.append(place)
    if places:
        _attach_maps(places, config)
    return places


def _cell(cell_north: int, cell_east: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    # Runs in a worker thread: close the cache's database connection that
    # this thread opened, so the pool does not leak one per call.
    try:
        # A cell is several Solr pages plus map lookups: wait for a parallel
        # fetch of the same cell instead of fetching it a second time.
        return cache_singleflight(
            f"riksarkivet:tora-cell:v1:{cell_north}:{cell_east}",
            _cache_seconds(config),
            lambda: _fetch_cell(cell_north, cell_east, config),
            lock_seconds=120,
            wait_seconds=60,
        )
    finally:
        connections.close_all()


def _cells(bbox: tuple[float, float, float, float]) -> list[tuple[int, int]]:
    west, south, east, north = bbox
    # Corners and edge midpoints: in SWEREF 99 TM a parallel bends, so the
    # lowest northing can lie mid-edge rather than at a corner.
    points = [
        geo.wgs84_to_sweref99tm(lon, lat)
        for lon in (west, (west + east) / 2, east)
        for lat in (south, (south + north) / 2, north)
    ]
    eastings = [p[0] for p in points]
    northings = [p[1] for p in points]
    north_range = range(
        math.floor(min(northings) / CELL_METRES), math.floor(max(northings) / CELL_METRES) + 1
    )
    east_range = range(
        math.floor(min(eastings) / CELL_METRES), math.floor(max(eastings) / CELL_METRES) + 1
    )
    return [(n, e) for n in north_range for e in east_range]


def places_in_bbox(bbox: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    """Historical settlements inside a WGS 84 ``(west, south, east, north)`` box.

    Each place carries the map sheets its coordinate was read from, oldest
    first. Raises ``RiksarkivetTooLargeError`` when the box spans more 10 km
    cells than ``MAX_CELLS``.
    """
    config = _config()
    cells = _cells(bbox)
    max_cells = int(config.get("MAX_CELLS", 16))
    if len(cells) > max_cells:
        raise RiksarkivetTooLargeError(
            f"The area spans {len(cells)} cells of 10 km; at most {max_cells} are allowed."
        )
    workers = max(1, min(int(config.get("WORKERS", 6)), len(cells)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        cell_places = list(pool.map(lambda cell: _cell(*cell, config), cells))

    west, south, east, north = bbox
    return [
        place
        for places in cell_places
        for place in places
        if west <= place["lon"] <= east and south <= place["lat"] <= north
    ]


def _history_items(
    context: str, place_uri: str, config: dict[str, Any], build: Callable[[dict], dict]
) -> list[dict[str, Any]]:
    items = [build(_subject(entry)[1]) for entry in _referencing(context, [place_uri], config)]
    return sorted(items, key=lambda item: (item.get("year") is None, item.get("year") or 0))


def _alternative_name(predicates: dict) -> dict[str, Any]:
    return {
        "name": _literal(predicates, SKOS_PREF_LABEL),
        "principle": _last_segment(_uri(predicates, DCTERMS + "conformsTo")),
    }


def _citation(predicates: dict) -> str | None:
    return _uri(predicates, DCTERMS + "bibliographicCitation") or _literal(
        predicates, DCTERMS + "bibliographicCitation"
    )


def _name_evidence(predicates: dict) -> dict[str, Any]:
    return {
        "name": _literal(predicates, SKOS_PREF_LABEL),
        "year": _year(_literal(predicates, DCTERMS + "date")),
        "spellings": _literal(predicates, DCTERMS + "description"),
        "source": _literal(predicates, DCTERMS + "source"),
        "citation": _citation(predicates),
    }


def _recorded_event(predicates: dict) -> dict[str, Any]:
    return {
        "year": _year(_literal(predicates, DCTERMS + "date")),
        "description": _literal(predicates, DCTERMS + "description"),
        "source": _literal(predicates, DCTERMS + "source"),
        "citation": _citation(predicates),
    }


def _fetch_place(place_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    uri = TORA + place_id
    query = (
        f"rdfType:{_escape(TORA_SCHEMA + 'HistoricalSettlementUnit')} AND public:true"
        f" AND metadata.object.literal:{place_id}"
    )
    place = next(
        (p for p in map(_place, _search(query, config)) if p is not None and p["uri"] == uri),
        None,
    )
    if place is None:
        return None
    _attach_maps([place], config)
    place["alternative_names"] = [
        item
        for item in _history_items(ALTERNATIVE_NAMES_CONTEXT, uri, config, _alternative_name)
        if item["name"]
    ]
    place["name_evidence"] = _history_items(NAME_EVIDENCE_CONTEXT, uri, config, _name_evidence)
    place["events"] = _history_items(RECORDED_EVENTS_CONTEXT, uri, config, _recorded_event)
    return place


def place(place_id: str) -> dict[str, Any] | None:
    """One settlement with its map sheets, alternative names, old spellings
    (name evidence) and recorded events, or None if TORA has no such place."""
    if not PLACE_ID.match(place_id or ""):
        return None
    config = _config()
    return cache_singleflight(
        f"riksarkivet:tora-place:v1:{place_id}",
        _cache_seconds(config),
        lambda: _fetch_place(place_id, config),
    )


def _fetch_sheet(image_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    links = _sheet_links(image_id, config)
    response = _get(f"{links['iiif_url']}/info.json", config)
    if response.status_code in (400, 404):
        return None
    raise_for_status(
        response,
        "Riksarkivet IIIF",
        error=RiksarkivetAPIError,
        rate_limited_error=RiksarkivetRateLimitedError,
    )
    try:
        info = response.json()
        width, height = int(info["width"]), int(info["height"])
    except (ValueError, KeyError, TypeError) as exc:
        raise RiksarkivetAPIError("Riksarkivet IIIF returned an unreadable info.json.") from exc

    # info.json is public even for volumes whose images are locked, so ask
    # for a tiny rendition to learn whether the images can be shown.
    probe = _get(f"{links['iiif_url']}/full/100,/0/default.jpg", config, stream=True)
    probe.close()
    if probe.status_code in (401, 403):
        is_open = False
    else:
        raise_for_status(
            probe,
            "Riksarkivet IIIF",
            error=RiksarkivetAPIError,
            rate_limited_error=RiksarkivetRateLimitedError,
        )
        is_open = True
    return {"image_id": image_id, "width": width, "height": height, "is_open": is_open, **links}


def sheet(image_id: str) -> dict[str, Any] | None:
    """A map sheet's pixel size, IIIF and viewer links, and whether its images
    are open; None if Riksarkivet has no such image."""
    if not IMAGE_ID.match(image_id or ""):
        return None
    config = _config()
    return cache_singleflight(
        f"riksarkivet:sheet:v1:{image_id}",
        _cache_seconds(config),
        lambda: _fetch_sheet(image_id, config),
    )

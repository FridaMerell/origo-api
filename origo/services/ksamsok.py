"""Client for K-samsök (Riksantikvarieämbetet's cultural-heritage search).

Used for two sources: ancient and historical remains from the Kulturmiljöregistret
(``kmr_lamningar``, "fornlämningar" and other remains) and listed buildings from
the Bebyggelseregistret (``bbrb``). Both are searched by a WGS 84 bounding box.
A building protected as a church is returned as kind ``church``.

No key. K-samsök answers JSON when asked with ``Accept: application/json``;
a single hit then comes back as an object instead of a one-item list. A
site's texts are read from its full record, where each carries its type.

An item's id is the path after ``http://kulturarvsdata.se/raa/``:
``lamning/<uuid>`` for a remain, ``bbr/<digits>`` for a building.

Photos are a third use. Museum photos in K-samsök almost never carry
coordinates, but they are tagged with parish (``parishName``) and county
(``countyName``). So the parish is looked up from the nearest remain, whose
records carry both fields, and the parish's photos are searched by name.
A photo's subject words (``tag``, e.g. "Kyrkor", "Flygbilder") come only in
the full ``presentation`` records, so a parish's photos are fetched whole in
that schema and cached; the photos of one word are picked out here.
"""

from concurrent.futures import ThreadPoolExecutor
import math
import re
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree

from django.conf import settings
from django.core.cache import caches
from django.db import connections

from origo.services.caching import cache_singleflight
from origo.services.geo import haversine_m
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    ExternalServiceTooLargeError,
    raise_for_status,
)

ITEM_BASE = "http://kulturarvsdata.se/raa/"
# Samnordisk runtextdatabas (Uppsala universitet) is in K-samsök too, as
# uu/srdb/<uuid>. Verified live: each inscription's owl:sameAs (list field
# sameAs) names its remain, e.g. U 1126 is lamning/27744ae6-...; of the nine
# around Alunda seven had one, U 1130 Klev and U 1131 Långörn none.
RUNE_BASE = "http://kulturarvsdata.se/uu/"
RUNE_REMAIN = "Runristning"
SERVICES = {"kmr_lamningar": "remain", "bbrb": "building", "srdb": "rune"}
# Verified live: a listed building comes as bbr/<digits> or bbrb/<digits>
# (Morkarla kyrka is bbrb/21420000040601).
ITEM_ID = re.compile(r"^(lamning/[0-9a-f-]{36}|bbrb?/\d{6,20}|srdb/[0-9a-f-]{36})$")
# isPartOf: a listed building's facility (anläggning), e.g. Granhammars
# herrgård bbr/21400000696485 is part of bbr/21300000013545 (verified live).
# Wikidata names the facility, so a manor already on the map is known.
LIST_FIELDS = "itemId,itemLabel,serviceName,itemSpecification,isPartOf,sameAs,lon,lat,url"
# A building protected as a church (kulturmiljölagen chapter 4) is a church:
# verified live, Alunda kyrka's itemSpecification is "Kyrkligt kulturminne.
# 4 kap. KML". Its bbr id is the same number as Svenska kyrkan's register
# gives as identitetRAA.
CHURCH_SPECIFICATION = "Kyrkligt kulturminne"
# A standing church is often also in the remains register, as a remain of
# type "Kyrka/kapell". No register links the two: K-samsök's building, the
# remain and Svenska kyrkan's record carry no id, relation or property of
# each other, and the remain's keyword (the church's name) is missing on
# some and is not in the list. They are taken as one church when each is
# the other's nearest and they lie within one church building of each other.
# Measured live: twelve such pairs (Alunda, Bälinge, Ärentuna, Gamla Uppsala,
# Sigtuna Mariakyrkan, two on Gotland, …) lay 1–25 m apart; remains of lost
# churches near a standing one lay 72–286 m away (Allhelgona and Sankt Peter
# in Lund, Skara domkyrka, Visby) and stay remains.
CHURCH_REMAIN = "Kyrka/kapell"
SAME_CHURCH_METRES = 50
# Tiles are picked with this margin (degrees, about 100 m), so that a
# church or remain just outside the view is weighed too.
PAIRING_MARGIN = 0.001
# A record's texts come with a type only in the full record (verified live:
# Alunda kyrka has Historik, Interiörbeskrivning, Exteriörbeskrivning,
# Takform and Byggnadsdel; a remain has Beskrivning, Orientering, Terräng,
# Placering and others). The long texts come first, in this order; the rest
# keep the record's order.
DESCRIPTION_ORDER = (
    "Beskrivning",
    "Historik",
    "Exteriörbeskrivning",
    "Interiörbeskrivning",
    "Ingående lämningar",
)
# "Ingående lämningar" runs its items together as "antal 1.Stensättning".
RUN_TOGETHER = re.compile(r"\.(?=[A-ZÅÄÖ])")


class KsamsokConfigurationError(ExternalServiceConfigurationError):
    """Raised when the K-samsök integration has no endpoint configured."""


class KsamsokAPIError(ExternalServiceError):
    """Raised when K-samsök cannot serve a complete, valid answer."""


class KsamsokRateLimitedError(KsamsokAPIError, ExternalServiceRateLimitedError):
    """Raised when K-samsök throttles requests (HTTP 429)."""


class KsamsokTooLargeError(KsamsokAPIError, ExternalServiceTooLargeError):
    """Raised when an area holds more items than the safety limit."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "KSAMSOK", {}) or {}
    if not config.get("URL"):
        raise KsamsokConfigurationError("K-samsök is not configured.")
    return config


def _search_page(query: str, fields: str, start: int, config: dict[str, Any]) -> tuple[int, list]:
    import requests

    try:
        response = requests.get(
            config["URL"],
            params={
                "method": "search",
                "recordSchema": "xml",
                "fields": fields,
                "hitsPerPage": int(config.get("PAGE_SIZE", 500)),
                "startRecord": start,
                "query": query,
            },
            headers={
                "Accept": "application/json",
                "User-Agent": config.get("USER_AGENT", "origo"),
            },
            timeout=float(config.get("TIMEOUT", 30)),
        )
    except requests.RequestException as exc:
        raise KsamsokAPIError("Could not reach K-samsök.") from exc
    raise_for_status(
        response, "K-samsök", error=KsamsokAPIError, rate_limited_error=KsamsokRateLimitedError
    )
    try:
        result = response.json()["result"]
        total = int(result.get("totalHits", 0))
        records = (result.get("records") or {}).get("record") or []
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise KsamsokAPIError("K-samsök returned an unreadable answer.") from exc
    if isinstance(records, dict):
        records = [records]
    return total, records


def _fields(record: dict[str, Any]) -> dict[str, list[Any]]:
    fields = record.get("field") or []
    if isinstance(fields, dict):
        fields = [fields]
    values: dict[str, list[Any]] = {}
    for field in fields:
        values.setdefault(field.get("name"), []).append(field.get("content"))
    return values


def _literal(value: Any) -> str:
    # The full record gives a text either bare or as {"@value": ..., "@language": "sv"}.
    if isinstance(value, dict):
        value = value.get("@value")
    return value.strip() if isinstance(value, str) else ""


def _description_nodes(node: Any) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        if str(node.get("@type", "")).endswith("ItemDescription"):
            kind = next((_literal(v) for k, v in node.items() if k.endswith(":type")), "")
            text = next((_literal(v) for k, v in node.items() if k.endswith(":desc")), "")
            if text:
                found.append((kind, text))
        for value in node.values():
            found.extend(_description_nodes(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_description_nodes(value))
    return found


def _paragraphs(kind: str, text: str) -> list[str]:
    parts = re.split(r"\n\s*\n", text)
    if kind == "Ingående lämningar":
        parts = [piece for part in parts for piece in RUN_TOGETHER.split(part)]
    return [" ".join(part.split()) for part in parts if part.strip()]


def _sections(record: Any) -> list[dict[str, Any]]:
    """The record's texts grouped by their type, long texts first."""
    sections: dict[str, list[str]] = {}
    for kind, text in _description_nodes(record):
        paragraphs = sections.setdefault(kind, [])
        paragraphs.extend(p for p in _paragraphs(kind, text) if p not in paragraphs)
    rank = {kind: index for index, kind in enumerate(DESCRIPTION_ORDER)}
    ordered = sorted(sections.items(), key=lambda pair: rank.get(pair[0], len(rank)))
    return [{"type": kind or None, "paragraphs": paragraphs} for kind, paragraphs in ordered]


def _fetch_sections(item_uri: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    import requests

    try:
        response = requests.get(
            config["URL"],
            params={"method": "search", "hitsPerPage": 1, "query": f'itemId="{item_uri}"'},
            headers={"Accept": "application/json", "User-Agent": config.get("USER_AGENT", "origo")},
            timeout=float(config.get("TIMEOUT", 30)),
        )
    except requests.RequestException as exc:
        raise KsamsokAPIError("Could not reach K-samsök.") from exc
    raise_for_status(
        response, "K-samsök", error=KsamsokAPIError, rate_limited_error=KsamsokRateLimitedError
    )
    try:
        return _sections(response.json())
    except ValueError as exc:
        raise KsamsokAPIError("K-samsök returned an unreadable answer.") from exc


def _item(record: dict[str, Any]) -> dict[str, Any] | None:
    values = _fields(record)
    item_uri = (values.get("itemId") or [""])[0] or ""
    kind = SERVICES.get((values.get("serviceName") or [None])[0])
    try:
        lon = float(values["lon"][0])
        lat = float(values["lat"][0])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    base = RUNE_BASE if kind == "rune" else ITEM_BASE
    if kind is None or not item_uri.startswith(base):
        return None
    specification = (values.get("itemSpecification") or [None])[0]
    if kind == "building" and isinstance(specification, str) and specification.startswith(CHURCH_SPECIFICATION):
        kind = "church"
    item = {
        "id": item_uri[len(base):],
        "uri": item_uri,
        "kind": kind,
        "name": (values.get("itemLabel") or [None])[0],
        "lon": lon,
        "lat": lat,
        "url": (values.get("url") or [None])[0],
    }
    facilities = [p[len(ITEM_BASE):] for p in values.get("isPartOf", []) if isinstance(p, str) and p.startswith(ITEM_BASE)]
    if kind in ("building", "church") and facilities:
        item["part_of"] = facilities
    if kind == "rune":
        item["remains"] = [
            p[len(ITEM_BASE):] for p in values.get("sameAs", []) if isinstance(p, str) and p.startswith(f"{ITEM_BASE}lamning/")
        ]
    return item


def _services_clause() -> str:
    return "(" + " OR ".join(f"serviceName={name}" for name in SERVICES) + ")"


def _fetch_in_bbox(bbox: tuple[float, float, float, float], config: dict[str, Any]) -> list[dict]:
    west, south, east, north = bbox
    query = f'boundingBox=/WGS84 "{west} {south} {east} {north}" AND {_services_clause()}'
    max_items = int(config.get("MAX_ITEMS", 5000))
    items: list[dict[str, Any]] = []
    start = 1
    while True:
        total, records = _search_page(query, LIST_FIELDS, start, config)
        if total > max_items:
            raise KsamsokTooLargeError(
                f"The area holds {total} heritage sites; at most {max_items} are allowed."
            )
        items.extend(
            item for item in (_item(r) for r in records) if item
        )
        start += len(records)
        if not records or start > total:
            return items


# Areas are fetched and cached in fixed tiles of this many degrees, so that
# panning reuses what is cached instead of caching every exact view.
TILE_DEGREES = 0.1


def _tile(x: int, y: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    # Runs in a worker thread: close the cache's database connection that
    # this thread opened, so the pool does not leak one per call.
    bbox = tuple(round(value * TILE_DEGREES, 5) for value in (x, y, x + 1, y + 1))
    try:
        return cache_singleflight(
            f"ksamsok:tile:v4:{x}:{y}",
            int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
            lambda: _fetch_in_bbox(bbox, config),
            lock_seconds=120,
            wait_seconds=60,
        )
    finally:
        connections.close_all()


def _items_around(bbox: tuple[float, float, float, float], config: dict[str, Any]) -> list[dict[str, Any]]:
    """Every item of the tiles covering the box and its pairing margin."""
    west, south, east, north = bbox
    tiles = [
        (x, y)
        for x in range(
            math.floor((west - PAIRING_MARGIN) / TILE_DEGREES),
            math.floor((east + PAIRING_MARGIN) / TILE_DEGREES) + 1,
        )
        for y in range(
            math.floor((south - PAIRING_MARGIN) / TILE_DEGREES),
            math.floor((north + PAIRING_MARGIN) / TILE_DEGREES) + 1,
        )
    ]
    max_tiles = int(config.get("MAX_TILES", 16))
    if len(tiles) > max_tiles:
        raise KsamsokTooLargeError(
            f"The area spans {len(tiles)} tiles; at most {max_tiles} are allowed."
        )
    workers = max(1, min(int(config.get("WORKERS", 4)), len(tiles)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tile_items = list(pool.map(lambda tile: _tile(*tile, config), tiles))
    # An item near a tile edge can be returned for both tiles.
    unique: dict[str, dict[str, Any]] = {}
    for items in tile_items:
        for item in items:
            unique.setdefault(item["id"], item)
    return list(unique.values())


def _church_remains(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each church's own remain, by the church's id (see CHURCH_REMAIN)."""
    churches = [item for item in items if item["kind"] == "church"]
    remains = [item for item in items if item["kind"] == "remain" and item["name"] == CHURCH_REMAIN]

    def distance(a: dict[str, Any], b: dict[str, Any]) -> float:
        return haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])

    pairs = {}
    for church in churches:
        remain = min(remains, key=lambda r: distance(church, r), default=None)
        if remain is None or distance(church, remain) > SAME_CHURCH_METRES:
            continue
        if min(churches, key=lambda c: distance(c, remain)) is church:
            pairs[church["id"]] = remain
    return pairs


def sites_in_bbox(bbox: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    """Remains and listed buildings inside a WGS 84 ``(west, south, east, north)``
    box; a church's own remain is left out, being the church. Raises
    ``KsamsokTooLargeError`` when the box spans more tiles than ``MAX_TILES``
    or a tile holds more than ``MAX_ITEMS`` hits."""
    west, south, east, north = bbox
    items = _items_around(bbox, _config())
    merged = {remain["id"] for remain in _church_remains(items).values()}
    # A remain with an inscription is a rune remain, its own dot; the
    # inscription is that remain and is not shown again. An inscription
    # without a remain on the map is a rune dot of its own.
    inscribed = _inscribed_remains(items)
    shown = []
    for item in items:
        if not (west <= item["lon"] <= east and south <= item["lat"] <= north) or item["id"] in merged:
            continue
        if item["kind"] == "rune" and any(remain in inscribed for remain in item["remains"]):
            continue
        if item["id"] in inscribed:
            item = {**item, "kind": "rune"}
        shown.append(item)
    return shown


def _inscribed_remains(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The inscriptions of each remain among the items, by the remain's id."""
    remains = {item["id"]: item for item in items if item["kind"] == "remain"}
    inscribed: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item["kind"] != "rune":
            continue
        present = [remains[remain] for remain in item["remains"] if remain in remains]
        # Verified live: U 1125 Krogsta names both its Runristning and the
        # grave field it stands in; the stone is the Runristning.
        own = [remain for remain in present if remain["name"] == RUNE_REMAIN] or present
        for remain in own:
            inscribed.setdefault(remain["id"], []).append(item)
    return inscribed


def remain_inscriptions(remain: dict[str, Any]) -> list[dict[str, Any]]:
    """The runic inscriptions (uu/srdb items) of a remain, as the map pairs them."""
    lon, lat = remain["lon"], remain["lat"]
    items = _items_around((lon, lat, lon, lat), _config())
    return _inscribed_remains(items).get(remain["id"], [])


def church_remain(church: dict[str, Any]) -> dict[str, Any] | None:
    """The church's own remain, as the map pairs them, or None."""
    lon, lat = church["lon"], church["lat"]
    items = _items_around((lon, lat, lon, lat), _config())
    return _church_remains(items).get(church["id"])


def _fetch_site(item_id: str, config: dict[str, Any]) -> dict[str, Any] | None:
    base = RUNE_BASE if item_id.startswith("srdb/") else ITEM_BASE
    _total, records = _search_page(f'itemId="{base}{item_id}"', LIST_FIELDS, 1, config)
    for record in records:
        item = _item(record)
        if item and item["id"] == item_id:
            return {**item, "description": _fetch_sections(item["uri"], config)}
    return None


def site(item_id: str) -> dict[str, Any] | None:
    """One remain or building with its texts grouped under their types, or None."""
    if not ITEM_ID.match(item_id or ""):
        return None
    config = _config()
    return cache_singleflight(
        f"ksamsok:item:v4:{item_id}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
        lambda: _fetch_site(item_id, config),
    )


# --- Parish photos -----------------------------------------------------------

DATA_BASE = "http://kulturarvsdata.se/"
PARISH_FIELDS = "parishName,countyName,lon,lat"
# Boxes (half-widths in degrees) tried in turn until one holds a remain.
PARISH_SEARCH_DEGREES = (0.02, 0.05, 0.1)
# Points within one grid cell share one parish lookup.
PARISH_GRID_DEGREES = 0.01
PHOTOS_PER_PAGE = 24
MAX_PHOTO_PAGE = 200
# A parish's photos are fetched whole (full records, about 2.5 kB each, in
# pages of PHOTO_FETCH_PAGE) and cached, so its subject words can be counted
# and chosen; at most this many.
MAX_PARISH_PHOTOS = 3000
PHOTO_FETCH_PAGE = 250


def _first(values: dict[str, list[Any]], name: str) -> Any:
    found = [value for value in values.get(name, []) if value not in (None, "")]
    return found[0] if found else None


def _cql_text(value: str) -> str:
    """A name inside a CQL string: quotes and backslashes would end it."""
    return value.replace("\\", "").replace('"', "")


def _fetch_parish(lon: float, lat: float, config: dict[str, Any]) -> dict[str, str] | None:
    scale = math.cos(math.radians(lat))
    for half in PARISH_SEARCH_DEGREES:
        box = f"{lon - half} {lat - half} {lon + half} {lat + half}"
        _total, records = _search_page(
            f'boundingBox=/WGS84 "{box}" AND serviceName=kmr_lamningar',
            PARISH_FIELDS,
            1,
            config,
        )
        candidates = []
        for record in records:
            values = _fields(record)
            parish = _first(values, "parishName")
            county = _first(values, "countyName")
            try:
                item_lon = float(_first(values, "lon"))
                item_lat = float(_first(values, "lat"))
            except (TypeError, ValueError):
                continue
            if parish and county:
                distance = ((item_lon - lon) * scale) ** 2 + (item_lat - lat) ** 2
                candidates.append((distance, parish, county))
        if candidates:
            _distance, parish, county = min(candidates)
            return {"parish": parish, "county": county}
    return None


def parish_at(lon: float, lat: float) -> dict[str, str] | None:
    """Parish and county of the remain nearest a WGS 84 point, or None when
    no remain lies within the widest search box."""
    config = _config()
    x = math.floor(lon / PARISH_GRID_DEGREES)
    y = math.floor(lat / PARISH_GRID_DEGREES)
    cell_lon = round((x + 0.5) * PARISH_GRID_DEGREES, 5)
    cell_lat = round((y + 0.5) * PARISH_GRID_DEGREES, 5)
    return cache_singleflight(
        f"ksamsok:parish:v1:{x}:{y}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
        lambda: _fetch_parish(cell_lon, cell_lat, config),
    )


def _https(url: Any) -> str | None:
    return url if isinstance(url, str) and url.startswith("https://") else None


PRES = "{http://kulturarvsdata.se/presentation#}"
YEAR = re.compile(r"^\s*(\d{4})")


def _search_presentation(
    query: str, start: int, size: int, config: dict[str, Any]
) -> tuple[int, list[ElementTree.Element]]:
    """One page of full records. Only this schema carries a photo's subject
    words (``tag``); the field search returns them empty."""
    import requests

    try:
        response = requests.get(
            config["URL"],
            params={
                "method": "search",
                "recordSchema": "presentation",
                "hitsPerPage": size,
                "startRecord": start,
                "query": query,
            },
            headers={"User-Agent": config.get("USER_AGENT", "origo")},
            timeout=float(config.get("TIMEOUT", 30)),
        )
    except requests.RequestException as exc:
        raise KsamsokAPIError("Could not reach K-samsök.") from exc
    raise_for_status(
        response, "K-samsök", error=KsamsokAPIError, rate_limited_error=KsamsokRateLimitedError
    )
    try:
        root = ElementTree.fromstring(response.content)
        total = int(root.findtext("totalHits") or 0)
    except (ElementTree.ParseError, ValueError) as exc:
        raise KsamsokAPIError("K-samsök returned an unreadable answer.") from exc
    return total, root.findall(f"records/record/{PRES}item")


def _text(element: ElementTree.Element, path: str) -> str | None:
    value = (element.findtext(path) or "").strip()
    return value or None


def _photo(item: ElementTree.Element) -> dict[str, Any] | None:
    """One photo, or None when it has no id or no image the page may load
    (an http image would be blocked as mixed content)."""
    item_uri = _text(item, f"{PRES}entityUri") or ""
    sources = {
        source.get("type"): (source.text or "").strip()
        for source in item.findall(f"{PRES}image/{PRES}src")
    }
    thumbnail = _https(sources.get("thumbnail"))
    if not item_uri.startswith(DATA_BASE) or not thumbnail:
        return None
    image = _https(sources.get("highres")) or _https(sources.get("lowres")) or thumbnail
    # "1961-01-01 00:00:00 - 1961-12-31 00:00:00": when the photo was taken.
    year = YEAR.match(_text(item, f"{PRES}context/{PRES}timeLabel") or "")
    html = next(
        (
            (rep.text or "").strip()
            for rep in item.findall(f"{PRES}representations/{PRES}representation")
            if rep.get("format") == "HTML"
        ),
        None,
    )
    tags = []
    for tag in item.findall(f"{PRES}tag"):
        name = (tag.text or "").strip()
        if name and name not in tags:
            tags.append(name)
    return {
        "id": item_uri[len(DATA_BASE):],
        "title": _text(item, f"{PRES}itemLabel"),
        "year": int(year.group(1)) if year else None,
        "photographer": _text(item, f"{PRES}image/{PRES}byline"),
        "thumbnail": thumbnail,
        "image": image,
        # A link opens in its own tab, so an http page is fine there.
        "url": html or item_uri,
        "tags": tags,
    }


def _fetch_photos(parish: str, county: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    """Every photo of the parish (at most MAX_PARISH_PHOTOS), in the
    source's order."""
    query = _photo_query(parish, county)
    # The first page gives the total; the rest are fetched side by side,
    # since one after another a large parish took several seconds.
    total, first = _search_presentation(query, 1, PHOTO_FETCH_PAGE, config)
    starts = range(1 + PHOTO_FETCH_PAGE, min(total, MAX_PARISH_PHOTOS) + 1, PHOTO_FETCH_PAGE)
    pages = [first]
    if starts:
        workers = max(1, min(int(config.get("WORKERS", 4)), len(starts)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pages.extend(
                pool.map(
                    lambda start: _search_presentation(
                        query, start, min(PHOTO_FETCH_PAGE, MAX_PARISH_PHOTOS - start + 1), config
                    )[1],
                    starts,
                )
            )
    return [photo for items in pages for photo in (_photo(item) for item in items) if photo]


def _tag_counts(photos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The parish's subject words, most used first, and how many photos have each."""
    counts: dict[str, int] = {}
    for photo in photos:
        for tag in photo["tags"]:
            counts[tag] = counts.get(tag, 0) + 1
    ranked = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].casefold()))
    return [{"name": name, "count": count} for name, count in ranked]


def _photo_query(parish: str, county: str) -> str:
    return (
        f'parishName="{_cql_text(parish)}" AND countyName="{_cql_text(county)}"'
        " AND itemType=foto AND thumbnailExists=j"
    )


def _fetch_first_photos(parish: str, county: str, config: dict[str, Any]) -> dict[str, Any]:
    """The parish's first page alone: one small request, so the list can
    show while the whole parish is still being fetched."""
    total, items = _search_presentation(_photo_query(parish, county), 1, PHOTOS_PER_PAGE, config)
    return {"total": total, "photos": [photo for photo in (_photo(item) for item in items) if photo]}


def parish_photos(
    lon: float, lat: float, page: int = 1, tag: str | None = None, quick: bool = False
) -> dict[str, Any]:
    """One page of photos from the parish at a WGS 84 point, optionally only
    those with one subject word (``tag``).

    ``tags`` lists every subject word of the parish with its count, so a
    chosen word can be switched without another request; ``total`` counts
    the photos the page is cut from.

    With ``quick``, while the whole parish is not yet cached, the first page
    is answered from one small request with ``complete`` false, ``tags``
    empty and K-samsök's own count as ``total``; the caller then asks again
    without ``quick`` for the rest."""
    if not 1 <= page <= MAX_PHOTO_PAGE:
        raise ValueError(f"page must be between 1 and {MAX_PHOTO_PAGE}.")
    config = _config()
    place = parish_at(lon, lat)
    result: dict[str, Any] = {
        "parish": None,
        "county": None,
        "complete": True,
        "tag": tag,
        "tags": [],
        "page": page,
        "per_page": PHOTOS_PER_PAGE,
        "total": 0,
        "photos": [],
    }
    if place is None:
        return result
    parish, county = place["parish"], place["county"]
    # Names hold spaces and å/ä/ö; quoted, the key stays portable.
    key = f"ksamsok:photos:v3:{quote(county)}:{quote(parish)}"
    cache_seconds = int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7))
    if quick and page == 1 and tag is None and caches["geodata"].get(key) is None:
        first = cache_singleflight(
            f"ksamsok:photos-first:v1:{quote(county)}:{quote(parish)}",
            cache_seconds,
            lambda: _fetch_first_photos(parish, county, config),
        )
        return {**result, "parish": parish, "county": county, "complete": False, **first}
    photos = cache_singleflight(
        key,
        cache_seconds,
        lambda: _fetch_photos(parish, county, config),
        lock_seconds=120,
        wait_seconds=60,
    )
    chosen = [photo for photo in photos if tag in photo["tags"]] if tag else photos
    start = (page - 1) * PHOTOS_PER_PAGE
    return {
        **result,
        "parish": parish,
        "county": county,
        "tags": _tag_counts(photos),
        "total": len(chosen),
        "photos": chosen[start:start + PHOTOS_PER_PAGE],
    }

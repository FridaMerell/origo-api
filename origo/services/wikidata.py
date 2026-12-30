"""Client for Wikidata's query service: manors (herrgårdar och säterier).

The registers K-samsök serves hold a manor only when it is a listed building,
and then as its buildings; Wikidata holds the manors as such, with a place,
their Swedish article and often a picture. No key; the query service asks
for a User-Agent that names the client.

A manor is an item that is an instance of one of MANOR_TYPES, verified live
over Uppland (17.0-18.5 E, 59.5-60.4 N): herrgårdshus 33, herrgård 6, gods 3,
säteri 1; slott and bruk are other things and left out. Every one of the 42
had a Swedish article.

A manor that is also a listed building names its BBR facility (P1260,
"Swedish Open Cultural Heritage URI"), e.g. Granhammar raa/bbr/21300000013545;
K-samsök gives each building its facility (``isPartOf``). Such a manor is
already on the map as that building, so ``ksamsok``'s caller leaves it out.

Areas are fetched in fixed tiles of TILE_DEGREES and cached, as for K-samsök.
"""

import math
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from django.conf import settings
from django.db import connections

from origo.services.caching import cache_singleflight
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    ExternalServiceTooLargeError,
    raise_for_status,
)

MANOR_TYPES = ("Q879050", "Q2116450", "Q1802963", "Q3354019", "Q12292478")
ENTITY = "http://www.wikidata.org/entity/"
QID = re.compile(r"^Q\d{1,12}$")
SOCH_BASE = "http://kulturarvsdata.se/raa/"
POINT = re.compile(r"^Point\(([-\d.eE]+) ([-\d.eE]+)\)$")
# Manors are few: one query covers a large tile (42 in Uppland took 4 s).
TILE_DEGREES = 0.5
WORKERS = 4


class WikidataConfigurationError(ExternalServiceConfigurationError):
    """Raised when Wikidata's query service is not configured."""


class WikidataAPIError(ExternalServiceError):
    """Raised when Wikidata's query service cannot answer."""


class WikidataRateLimitedError(WikidataAPIError, ExternalServiceRateLimitedError):
    """Raised when Wikidata throttles requests (HTTP 429)."""


class WikidataTooLargeError(WikidataAPIError, ExternalServiceTooLargeError):
    """Raised when an area spans more tiles than allowed."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "WIKIDATA", {}) or {}
    if not config.get("SPARQL_URL"):
        raise WikidataConfigurationError("Wikidata is not configured.")
    return config


def _query(sparql: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    import requests

    try:
        response = requests.get(
            config["SPARQL_URL"],
            params={"query": sparql, "format": "json"},
            headers={"User-Agent": config.get("USER_AGENT", "origo-historical-map/1.0")},
            timeout=float(config.get("TIMEOUT", 60)),
        )
    except requests.RequestException as exc:
        raise WikidataAPIError("Could not reach Wikidata.") from exc
    raise_for_status(response, "Wikidata", error=WikidataAPIError, rate_limited_error=WikidataRateLimitedError)
    try:
        return response.json()["results"]["bindings"]
    except (ValueError, KeyError, TypeError) as exc:
        raise WikidataAPIError("Wikidata returned an unreadable answer.") from exc


def _value(row: dict[str, Any], name: str) -> str | None:
    value = (row.get(name) or {}).get("value")
    return value if isinstance(value, str) and value else None


def _types() -> str:
    return " ".join(f"wd:{qid}" for qid in MANOR_TYPES)


def _fetch_tile(bbox: tuple[float, float, float, float], config: dict[str, Any]) -> list[dict[str, Any]]:
    west, south, east, north = bbox
    rows = _query(
        f"""SELECT ?item ?itemLabel ?coord ?soch WHERE {{
          VALUES ?type {{ {_types()} }}
          SERVICE wikibase:box {{
            ?item wdt:P625 ?coord .
            bd:serviceParam wikibase:cornerSouthWest "Point({west} {south})"^^geo:wktLiteral .
            bd:serviceParam wikibase:cornerNorthEast "Point({east} {north})"^^geo:wktLiteral .
          }}
          ?item wdt:P31 ?type .
          OPTIONAL {{ ?item wdt:P1260 ?soch }}
          SERVICE wikibase:label {{ bd:serviceParam wikibase:language "sv,en". }}
        }}""",
        config,
    )
    manors: dict[str, dict[str, Any]] = {}
    for row in rows:
        uri, point = _value(row, "item"), POINT.match(_value(row, "coord") or "")
        if not uri or not uri.startswith(ENTITY) or not point:
            continue
        qid = uri[len(ENTITY):]
        manor = manors.setdefault(
            qid,
            {
                "id": f"wikidata/{qid}",
                "kind": "manor",
                "name": _value(row, "itemLabel"),
                "lon": float(point[1]),
                "lat": float(point[2]),
                "url": uri,
                "same_as": [],
            },
        )
        soch = _value(row, "soch")
        # P1260 is given without the base, as raa/bbr/21300000013545.
        if soch and soch.startswith("raa/") and soch[len("raa/"):] not in manor["same_as"]:
            manor["same_as"].append(soch[len("raa/"):])
    return list(manors.values())


def _tile(x: int, y: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    # Runs in a worker thread: close the cache's database connection that
    # this thread opened, so the pool does not leak one per call.
    bbox = tuple(round(value * TILE_DEGREES, 5) for value in (x, y, x + 1, y + 1))
    try:
        return cache_singleflight(
            f"wikidata:manors:v1:{x}:{y}",
            int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 30)),
            lambda: _fetch_tile(bbox, config),
            lock_seconds=120,
            wait_seconds=60,
        )
    finally:
        connections.close_all()


def manors_in_bbox(bbox: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    """Manors inside a WGS 84 ``(west, south, east, north)`` box, each with
    the BBR facilities it is (``same_as``)."""
    config = _config()
    west, south, east, north = bbox
    tiles = [
        (x, y)
        for x in range(math.floor(west / TILE_DEGREES), math.floor(east / TILE_DEGREES) + 1)
        for y in range(math.floor(south / TILE_DEGREES), math.floor(north / TILE_DEGREES) + 1)
    ]
    max_tiles = int(config.get("MAX_TILES", 6))
    if len(tiles) > max_tiles:
        raise WikidataTooLargeError(f"The area spans {len(tiles)} tiles; at most {max_tiles} are allowed.")
    with ThreadPoolExecutor(max_workers=max(1, min(WORKERS, len(tiles)))) as pool:
        tile_items = list(pool.map(lambda tile: _tile(*tile, config), tiles))
    seen: set[str] = set()
    manors = []
    for items in tile_items:
        for item in items:
            inside = west <= item["lon"] <= east and south <= item["lat"] <= north
            if inside and item["id"] not in seen:
                seen.add(item["id"])
                manors.append(item)
    return manors


def _year(value: str | None) -> int | None:
    # Wikidata's dates are xsd:dateTime, e.g. 1752-01-01T00:00:00Z.
    match = re.match(r"^(-?\d{1,4})-", value or "")
    return int(match[1]) if match else None


def _fetch_manor(qid: str, config: dict[str, Any]) -> dict[str, Any] | None:
    rows = _query(
        f"""SELECT ?itemLabel ?itemDescription ?coord ?typeLabel ?inception ?image ?article WHERE {{
          VALUES ?item {{ wd:{qid} }}
          VALUES ?type {{ {_types()} }}
          ?item wdt:P31 ?type ; wdt:P625 ?coord .
          OPTIONAL {{ ?item wdt:P571 ?inception }}
          OPTIONAL {{ ?item wdt:P18 ?image }}
          OPTIONAL {{ ?article schema:about ?item ; schema:isPartOf <https://sv.wikipedia.org/> }}
          SERVICE wikibase:label {{ bd:serviceParam wikibase:language "sv,en". }}
        }}""",
        config,
    )
    first = next((row for row in rows if POINT.match(_value(row, "coord") or "")), None)
    if first is None:
        return None
    point = POINT.match(_value(first, "coord") or "")
    types = []
    for row in rows:
        label = _value(row, "typeLabel")
        if label and label not in types:
            types.append(label)
    years = [year for year in (_year(_value(row, "inception")) for row in rows) if year is not None]
    image = _value(first, "image")
    article = _value(first, "article")
    return {
        "id": f"wikidata/{qid}",
        "kind": "manor",
        "name": _value(first, "itemLabel"),
        "lon": float(point[1]),
        "lat": float(point[2]),
        "url": article or f"https://www.wikidata.org/wiki/{qid}",
        # The same shape as a K-samsök site; Wikidata has no texts.
        "description": [],
        "manor": {
            "types": types,
            "summary": _value(first, "itemDescription"),
            "inception": min(years) if years else None,
            # Commons' Special:FilePath scales a picture by width.
            "image": f"{image}?width=640" if image else None,
            "article": article,
            "wikidata": f"https://www.wikidata.org/wiki/{qid}",
        },
    }


def manor(qid: str) -> dict[str, Any] | None:
    """One manor with its types, short description, year it was founded,
    picture and Swedish article; None for an id that is no manor."""
    if not QID.match(qid or ""):
        return None
    config = _config()
    return cache_singleflight(
        f"wikidata:manor:v1:{qid}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 30)),
        lambda: _fetch_manor(qid, config),
    )

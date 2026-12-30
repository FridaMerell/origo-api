"""Client for Isof's (Institutet för språk och folkminnen) open archive data:
the place-name register (Ortnamnsregistret) and Sägenkartan's legends.
Both are open under CC BY; no key.

Neither places anything closer than its parish: every place name of a parish
carries the parish's own centre (verified live: all 500 names of Alunda sn
at 60.071689, 18.069668), and a legend is filed under the parish it was
collected in. So both are read for the parish a place lies in, which
K-samsök gives by name (see ``ksamsok.parish_at``). Isof's parishes are
named "Alunda sn"; among those with the place's parish name the nearest is
taken, since names repeat across the country (there are several Tuna sn).

The place-name register (``PlaceNameService``) gives a parish's names and,
for one name, its archive cards: each a scan of the card with the name's
recorded spellings and their years (Foghammar in Alunda sn: 11 cards, the
oldest attestation from 1312). Sägenkartan's service lists the parishes
that have legends and gives a parish's legends with their full text.
"""

from typing import Any

from django.conf import settings

from origo.services.caching import cache_singleflight
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    raise_for_status,
)
from origo.services.geo import haversine_m

PARISH_LIST_SECONDS = 60 * 60 * 24 * 30
# Only names of settlements have archive cards worth showing for a place.
SETTLEMENT_TYPES = ("bebyggelse", "bebyggelsenamn")
MAX_NAMES = 50
MAX_CARDS = 100
# Sägenkartan's own filter for its material: archived and printed legends from Sweden.
LEGEND_FILTER = {"type": "arkiv,tryckt", "country": "sweden", "categorytypes": "sägner"}
MAX_LEGENDS = 200


class IsofConfigurationError(ExternalServiceConfigurationError):
    """Raised when Isof's services are not configured."""


class IsofAPIError(ExternalServiceError):
    """Raised when Isof's services cannot answer."""


class IsofRateLimitedError(IsofAPIError, ExternalServiceRateLimitedError):
    """Raised when Isof throttles requests (HTTP 429)."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "ISOF", {}) or {}
    if not config.get("PLACE_NAME_URL") or not config.get("LEGEND_URL"):
        raise IsofConfigurationError("Isof's services are not configured.")
    return config


def _get(url: str, params: dict[str, Any], config: dict[str, Any]) -> Any:
    import requests

    try:
        response = requests.get(
            url,
            params=params,
            headers={"User-Agent": config.get("USER_AGENT", "origo")},
            timeout=float(config.get("TIMEOUT", 20)),
        )
    except requests.RequestException as exc:
        raise IsofAPIError("Could not reach Isof.") from exc
    raise_for_status(response, "Isof", error=IsofAPIError, rate_limited_error=IsofRateLimitedError)
    try:
        return response.json()
    except ValueError as exc:
        raise IsofAPIError("Isof returned an unreadable answer.") from exc


def _parish_name(name: str) -> str:
    name = name.strip().lower()
    for suffix in (" sn", " socken"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _nearest(parishes: list[dict[str, Any]], name: str, lon: float, lat: float) -> dict[str, Any] | None:
    wanted = _parish_name(name)
    same = [p for p in parishes if _parish_name(p["name"]) == wanted]
    return min(same, key=lambda p: haversine_m(lat, lon, p["lat"], p["lon"]), default=None)


# --- Place names ---------------------------------------------------------------


def _fetch_name_parishes(config: dict[str, Any]) -> list[dict[str, Any]]:
    payload = _get(f"{config['PLACE_NAME_URL']}/geo-reference/parishes", {}, config)
    rows = payload if isinstance(payload, list) else []
    return [
        {"id": row["id"], "name": row["name"], "lon": row["longitude"], "lat": row["latitude"]}
        for row in rows
        if isinstance(row, dict)
        and row.get("id") is not None
        and isinstance(row.get("name"), str)
        and isinstance(row.get("longitude"), (int, float))
        and isinstance(row.get("latitude"), (int, float))
    ]


def _year(value: Any) -> int | None:
    # The oldest attestation comes as yyyymmdd with zeros for what is not
    # known, as text (verified live: "13120000" is 1312, "14090723" is
    # 23 July 1409).
    text = str(value) if isinstance(value, (int, str)) else ""
    return int(text[:4]) if len(text) == 8 and text.isdigit() else None


def _fetch_cards(name_id: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    base = config["PLACE_NAME_URL"]
    payload = _get(f"{base}/place-name-basis", {"place-name-id": name_id, "page-size": MAX_CARDS}, config)
    cards = []
    for card in payload.get("place_name_basis") or [] if isinstance(payload, dict) else []:
        if not isinstance(card, dict) or not card.get("has_front_side_image"):
            continue
        cards.append(
            {
                "id": card["id"],
                "year": _year(card.get("evidence_year_oldest")),
                "image": f"{base}/place-name-basis/{card['id']}/image/front-side",
            }
        )
    return sorted(cards, key=lambda card: (card["year"] is None, card["year"] or 0))


def _fetch_place_names(parish_id: int, name: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    payload = _get(
        f"{config['PLACE_NAME_URL']}/place-names",
        {"parish-id": parish_id, "place-name": name, "page-size": MAX_NAMES},
        config,
    )
    wanted = name.strip().lower()
    names = [
        row
        for row in (payload.get("place_names") or [] if isinstance(payload, dict) else [])
        if isinstance(row, dict)
        and str(row.get("place_name", "")).strip().lower() == wanted
        and row.get("place_type") in SETTLEMENT_TYPES
    ]
    result = []
    for row in names:
        cards = _fetch_cards(row["id"], config)
        years = [card["year"] for card in cards if card["year"] is not None]
        result.append(
            {
                "id": row["id"],
                "name": row["place_name"],
                "type": row["place_type"],
                "oldest_year": min(years) if years else None,
                "cards": cards,
            }
        )
    return result


def place_names(parish: str, name: str, lon: float, lat: float) -> dict[str, Any]:
    """The archive cards of the settlement with this name in the parish at
    the point: ``{"parish": "Alunda sn" | None, "names": [...]}``."""
    config = _config()
    parishes = cache_singleflight(
        "isof:name-parishes:v1", PARISH_LIST_SECONDS, lambda: _fetch_name_parishes(config)
    )
    found = _nearest(parishes, parish, lon, lat)
    if found is None or not name.strip():
        return {"parish": found["name"] if found else None, "names": []}
    names = cache_singleflight(
        f"isof:names:v1:{found['id']}:{name.strip().lower()}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
        lambda: _fetch_place_names(found["id"], name, config),
    )
    return {"parish": found["name"], "names": names}


# --- Legends ---------------------------------------------------------------------


def _fetch_legend_parishes(config: dict[str, Any]) -> list[dict[str, Any]]:
    payload = _get(f"{config['LEGEND_URL']}/socken/", LEGEND_FILTER, config)
    rows = payload.get("data") if isinstance(payload, dict) else None
    parishes = []
    for row in rows or []:
        # Verified live: location is [lat, lon].
        location = row.get("location") if isinstance(row, dict) else None
        if not (isinstance(location, list) and len(location) == 2 and isinstance(row.get("name"), str)):
            continue
        count = row.get("doc_count")
        parishes.append({
            "id": str(row["id"]),
            "name": row["name"],
            "lat": location[0],
            "lon": location[1],
            "count": count if isinstance(count, int) else None,
        })
    return parishes


def _legend_parishes(config: dict[str, Any]) -> list[dict[str, Any]]:
    return cache_singleflight(
        "isof:legend-parishes:v2",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
        lambda: _fetch_legend_parishes(config),
    )


def legend_parishes_in_bbox(bbox: tuple[float, float, float, float]) -> list[dict[str, Any]]:
    """The parishes with legends inside the box, as map points. Sägenkartan
    places a legend only by its parish (verified live: ``places`` holds the
    parish and its centre), so a parish's legends are one point at its centre.
    Read from the cached list of the 595 parishes: no request per view."""
    west, south, east, north = bbox
    return [
        {
            "id": f"isof/{parish['id']}",
            "kind": "legends",
            "name": parish["name"],
            "lon": parish["lon"],
            "lat": parish["lat"],
            "count": parish["count"],
        }
        for parish in _legend_parishes(_config())
        if west <= parish["lon"] <= east and south <= parish["lat"] <= north
    ]


def parish_legends(parish_id: str) -> dict[str, Any] | None:
    """One parish's legends as a map point's details, or None."""
    config = _config()
    parish = next((p for p in _legend_parishes(config) if p["id"] == parish_id), None)
    if parish is None:
        return None
    items = cache_singleflight(
        f"isof:legends:v1:{parish_id}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
        lambda: _fetch_legends(parish_id, config),
    )
    return {
        "id": f"isof/{parish_id}",
        "kind": "legends",
        "name": parish["name"],
        "lon": parish["lon"],
        "lat": parish["lat"],
        "description": [],
        "legends": items,
    }


def _legend(source: dict[str, Any]) -> dict[str, Any] | None:
    text = source.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    year = source.get("year")
    categories = [t.get("name") for t in source.get("taxonomy") or [] if isinstance(t, dict) and t.get("name")]
    return {
        "id": str(source.get("id")),
        "title": source.get("title") or None,
        "text": text.strip(),
        "year": int(year[:4]) if isinstance(year, str) and year[:4].isdigit() else None,
        "categories": categories,
        "source": source.get("source") or (source.get("archive") or {}).get("archive") or None,
    }


def _fetch_legends(parish_id: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    payload = _get(
        f"{config['LEGEND_URL']}/documents/",
        {**LEGEND_FILTER, "socken_id": parish_id, "size": MAX_LEGENDS},
        config,
    )
    rows = payload.get("data") if isinstance(payload, dict) else None
    legends = [_legend(row.get("_source") or {}) for row in rows or [] if isinstance(row, dict)]
    return [legend for legend in legends if legend]



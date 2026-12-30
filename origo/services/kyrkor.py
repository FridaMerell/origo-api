"""A church's history from Svenska kyrkan's church building register
(Kyrkobyggnadsregistret, KBR), for the historical map.

The map finds churches through K-samsök, by area: a listed building
protected as a church (see ksamsok.CHURCH_SPECIFICATION). Only when one is
opened is KBR asked, and only about that church. KBR cannot be searched by
id from another register, so it is searched by the church's name. The
building whose ``identitetRAA`` is the K-samsök number is taken (verified
live: Alunda kyrka is bbr/21400000444523 in K-samsök and identitetRAA
21400000444523 in KBR); a K-samsök item numbered otherwise (Morkarla kyrka
is bbrb/21420000040601, identitetRAA 21400000444534) is matched like Apsis
does, by name and position. The request goes through the Apsis client,
which holds the API key.
"""

from typing import Any

from origo.services.caching import cache_singleflight
from origo.services.errors import ExternalServiceConfigurationError, ExternalServiceError
from origo.services.geo import haversine_m, sweref99tm_to_wgs84

FACTS_SECONDS = 60 * 60 * 24 * 7
# Several churches share a name (KBR has three "Dalby kyrka").
NAME_MATCHES = 20
# How far KBR's building may lie from K-samsök's and still be the same church.
MATCH_RADIUS_METRES = 500

# KBR's own field names (verified live on Alunda kyrka) and what the map
# calls them. Only these reach the page.
FACT_FIELDS = {
    "nybyggnadFran": "built_from",
    "nybyggnadTill": "built_to",
    "invigning": "consecrated",
    "renoveradFran": "renovated_from",
    "renoveradTill": "renovated_to",
    "materialStomme": "frame",
    "materialFasad": "facade",
    "skyddEnligtKML": "protection",
    "ursprungligAnvandning": "original_use",
    "nuvarandeAnvandning": "current_use",
    "agandeEnhet": "parish",
    "stift": "diocese",
    "byggarea": "floor_area",
}


class ChurchConfigurationError(ExternalServiceConfigurationError):
    """Raised when Svenska kyrkan's API key is not configured."""


class ChurchAPIError(ExternalServiceError):
    """Raised when Svenska kyrkan's API cannot answer."""


def _get(params: dict[str, Any]) -> Any:
    from apsis.services import svenska_kyrkan

    try:
        return svenska_kyrkan._get(svenska_kyrkan.KBR_BASE_URL, "/byggnader", params)
    except svenska_kyrkan.SvenskaKyrkanConfigurationError as exc:
        raise ChurchConfigurationError(str(exc)) from exc
    except svenska_kyrkan.SvenskaKyrkanAPIError as exc:
        raise ChurchAPIError(str(exc)) from exc


def _distance(building: dict[str, Any], lon: float, lat: float) -> float | None:
    # Verified live: xKoordinat is the SWEREF 99 TM easting, yKoordinat the northing.
    easting, northing = building.get("xKoordinat"), building.get("yKoordinat")
    if not isinstance(easting, (int, float)) or not isinstance(northing, (int, float)):
        return None
    building_lon, building_lat = sweref99tm_to_wgs84(easting, northing)
    return haversine_m(lat, lon, building_lat, building_lon)


def _facts(building: dict[str, Any]) -> dict[str, Any]:
    facts = {key: building.get(field) for field, key in FACT_FIELDS.items()}
    return {key: value for key, value in facts.items() if value not in (None, "")}


def _fetch_facts(number: str, name: str, lon: float, lat: float) -> dict[str, Any] | None:
    payload = _get({"kyrka": "true", "namn": name, "fields": "*", "limit": NAME_MATCHES})
    buildings = [b for b in (payload if isinstance(payload, list) else []) if isinstance(b, dict)]
    for building in buildings:
        if str(building.get("identitetRAA")) == number:
            return _facts(building)
    near = [
        (distance, building)
        for building in buildings
        if building.get("namn") == name
        and (distance := _distance(building, lon, lat)) is not None
        and distance <= MATCH_RADIUS_METRES
    ]
    return _facts(min(near, key=lambda pair: pair[0])[1]) if near else None


def church_facts(number: str, name: str | None, lon: float, lat: float) -> dict[str, Any] | None:
    """The KBR facts of the church with this K-samsök number, or of the church
    with the same name within MATCH_RADIUS_METRES; None when there is none."""
    if not number.isdigit() or not name:
        return None
    return cache_singleflight(
        f"kyrkor:facts:v3:{number}", FACTS_SECONDS, lambda: _fetch_facts(number, name, lon, lat)
    )

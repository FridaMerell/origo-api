"""Client for Riksantikvarieämbetet's view service for remains (Fornlämningar
och övriga kulturhistoriska lämningar, visning, WMS).

No key. The map shows remains as points from K-samsök; this service adds the
register's own facts for one remain: RAÄ number, type of remain, antiquarian
assessment, status and the date it was last seen in the field.

A WMS answers "what is at this pixel" (GetFeatureInfo) as JSON, so the facts
are read at the remain's own coordinate, in a small box around it. Several
remains can lie there (a remain inside a delimited area); the one with the
same id as K-samsök's remain is chosen. Verified live: for five remains at
Gamla Uppsala, K-samsök's ``lamning/<uuid>`` and the WMS feature's ``id``
were the same uuid.
"""

import math
from typing import Any

from django.conf import settings

from origo.services.caching import cache_singleflight
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    raise_for_status,
)

# Every layer of a remain's antiquarian assessment.
LAYERS = "fornlamning,mojligfornlamning,ovrkulthistlamning,ejkulthistlamning,ingenantikvariskbedomning"
# Half the side of the box asked about, in metres, and its size in pixels:
# about 0.6 m per pixel, so the centre pixel is the remain's own point.
BOX_METRES = 30
BOX_PIXELS = 101
EARTH_RADIUS = 6378137


class RaaConfigurationError(ExternalServiceConfigurationError):
    """Raised when the RAÄ remains service has no URL configured."""


class RaaAPIError(ExternalServiceError):
    """Raised when RAÄ's service cannot answer."""


class RaaRateLimitedError(RaaAPIError, ExternalServiceRateLimitedError):
    """Raised when RAÄ throttles requests (HTTP 429)."""


def _config() -> dict[str, Any]:
    config = getattr(settings, "RAA_LAMNINGAR", {}) or {}
    if not config.get("URL"):
        raise RaaConfigurationError("RAÄ remains service is not configured.")
    return config


def _mercator(lon: float, lat: float) -> tuple[float, float]:
    x = math.radians(lon) * EARTH_RADIUS
    y = math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * EARTH_RADIUS
    return x, y


def _facts(properties: dict[str, Any]) -> dict[str, Any]:
    def text(name: str) -> str | None:
        value = properties.get(name)
        return str(value).strip() or None if value is not None else None

    return {
        "raa_number": text("raa_nummer"),
        "number": text("lamningsnummer"),
        "type": text("lamningstyp"),
        "assessment": text("antikvarisk_bedomning"),
        "status": text("aktualitetsstatus"),
        "field_date": text("faltdatum"),
    }


def _fetch(uuid: str, lon: float, lat: float, config: dict[str, Any]) -> dict[str, Any] | None:
    import requests

    x, y = _mercator(lon, lat)
    half = BOX_METRES
    try:
        response = requests.get(
            config["URL"],
            params={
                "service": "WMS",
                "request": "GetFeatureInfo",
                "version": "1.3.0",
                "layers": LAYERS,
                "query_layers": LAYERS,
                "styles": "",
                "crs": "EPSG:3857",
                "bbox": f"{x - half},{y - half},{x + half},{y + half}",
                "width": BOX_PIXELS,
                "height": BOX_PIXELS,
                "i": BOX_PIXELS // 2,
                "j": BOX_PIXELS // 2,
                "info_format": "application/json",
                "feature_count": 10,
            },
            headers={"User-Agent": config.get("USER_AGENT", "origo")},
            timeout=float(config.get("TIMEOUT", 15)),
        )
    except requests.RequestException as exc:
        raise RaaAPIError("Could not reach RAÄ.") from exc
    raise_for_status(response, "RAÄ", error=RaaAPIError, rate_limited_error=RaaRateLimitedError)
    try:
        features = response.json().get("features") or []
    except (ValueError, AttributeError) as exc:
        raise RaaAPIError("RAÄ returned an unreadable answer.") from exc
    for feature in features:
        properties = (feature or {}).get("properties") or {}
        if properties.get("id") == uuid:
            return _facts(properties)
    return None


def remain_facts(uuid: str, lon: float, lat: float) -> dict[str, Any] | None:
    """The register's facts for the remain with this uuid at this point, or
    None when RAÄ has no remain with that id there."""
    config = _config()
    return cache_singleflight(
        f"raa:remain:v1:{uuid}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 7)),
        lambda: _fetch(uuid, lon, lat, config),
    )

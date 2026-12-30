"""Client for Lantmäteriet's historical orthophotos (Ortofoto historiska Visning).

A WMS behind the Geotorget account (Basic authentication, the same account as
the other Lantmäteriet products). Its credentials must never reach a browser,
so the frontend asks the backend for web-mercator tiles and the backend asks
the WMS for each tile as a GetMap in EPSG:3857, which the service supports.

Every photo layer the service lists is offered (read from its
GetCapabilities): the nationwide reference years 1960 (flown 1949-1970) and
1975 in black and white at 0.5 m, the years 1993-2005 in black and white at
1 m, 2002-2005 in colour at 0.5 m and 2003-2005 in infrared at 0.5 m. A layer
is named by a key such as "1960", "2003-farg" or "2004-ir". The photos never
change, so a fetched tile is cached for a long time.
"""

from concurrent.futures import ThreadPoolExecutor
import math
from typing import Any

from django.conf import settings
from django.db import connections

from origo.services.caching import cache_singleflight
from origo.services.errors import (
    ExternalServiceConfigurationError,
    ExternalServiceError,
    ExternalServiceRateLimitedError,
    raise_for_status,
)

LAYERS = {
    "1960": "OI.Histortho_60",
    "1975": "OI.Histortho_75",
    **{str(year): f"OI.Histortho_bw_{year}" for year in range(1993, 2006)},
    **{f"{year}-farg": f"OI.Histortho_color_{year}" for year in range(2002, 2006)},
    **{f"{year}-ir": f"OI.Histortho_ir_{year}" for year in range(2003, 2006)},
}
# The WMS spends its time per request, not per pixel (measured: 256 px
# 1-7 s, 512 px 1-4 s), so tiles are 512 px: a quarter of the requests for
# the same area. A 512 px tile of zoom z shows at map zoom z + 1, so the map's
# zoom 12 asks for tiles of zoom 11; at zoom 17 a pixel is about 0.6 m, near
# the photos' own 0.5 m.
MIN_ZOOM = 11
MAX_ZOOM = 17
TILE_SIZE = 512
# Rough bounds of Sweden: tiles wholly outside hold no photo, so no request.
SWEDEN = (10.0, 55.0, 24.5, 69.5)
HALF_WORLD = 20037508.342789244


class OrthophotoConfigurationError(ExternalServiceConfigurationError):
    """Raised when the orthophoto integration has no endpoint configured."""


class OrthophotoAPIError(ExternalServiceError):
    """Raised when Lantmäteriet cannot serve a tile."""


class OrthophotoRateLimitedError(OrthophotoAPIError, ExternalServiceRateLimitedError):
    """Raised when Lantmäteriet throttles requests (HTTP 429)."""


def _config() -> dict[str, Any]:
    return getattr(settings, "LANTMATERIET_HISTORICAL_ORTHOPHOTO", {}) or {}


def _tile_lonlat_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2**z

    def lat(row: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / n))))

    return (x / n * 360 - 180, lat(y + 1), (x + 1) / n * 360 - 180, lat(y))


def _tile_mercator_bbox(z: int, x: int, y: int) -> str:
    size = 2 * HALF_WORLD / 2**z
    west = -HALF_WORLD + x * size
    north = HALF_WORLD - y * size
    return f"{west},{north - size},{west + size},{north}"


def is_valid_tile(layer: str, z: int, x: int, y: int) -> bool:
    """Whether the tile is of a known layer at an allowed zoom and touches Sweden."""
    if layer not in LAYERS or not MIN_ZOOM <= z <= MAX_ZOOM:
        return False
    if not (0 <= x < 2**z and 0 <= y < 2**z):
        return False
    west, south, east, north = _tile_lonlat_bounds(z, x, y)
    s_west, s_south, s_east, s_north = SWEDEN
    return east > s_west and west < s_east and north > s_south and south < s_north


def _fetch_tile(layer: str, z: int, x: int, y: int, config: dict[str, Any]) -> bytes:
    import requests

    # The other Lantmäteriet products' helper builds the same Basic header.
    from tempus.services.lantmateriet import _authorization_header

    try:
        response = requests.get(
            config["BASE_URL"],
            params={
                "service": "WMS",
                "request": "GetMap",
                "version": "1.3.0",
                "layers": LAYERS[layer],
                "styles": "",
                "crs": "EPSG:3857",
                "bbox": _tile_mercator_bbox(z, x, y),
                "width": TILE_SIZE,
                "height": TILE_SIZE,
                "format": "image/jpeg",
            },
            headers={"Authorization": _authorization_header(config)},
            timeout=float(config.get("TIMEOUT", 15)),
        )
    except requests.RequestException as exc:
        raise OrthophotoAPIError("Could not reach Lantmäteriet.") from exc
    raise_for_status(
        response,
        "Lantmäteriet historical orthophotos",
        error=OrthophotoAPIError,
        rate_limited_error=OrthophotoRateLimitedError,
    )
    # A WMS reports its own errors as XML with status 200.
    if not response.headers.get("Content-Type", "").startswith("image/"):
        raise OrthophotoAPIError("Lantmäteriet answered without an image.")
    return response.content


# Outside a layer's coverage the WMS answers a blank tile: about 1 kB as
# JPEG, while a tile with photo in it was 58-78 kB (measured over Alunda,
# where only 1960, 1975, 1995 and 2000 had photos). A layer counts as present
# when its overview tile is larger than this.
BLANK_TILE_BYTES = 4096
# The overview tile: zoom 11 at 512 px covers about 20 km.
COVERAGE_ZOOM = MIN_ZOOM


def layers_at(lon: float, lat: float) -> list[str]:
    """The layers with photos in the overview tile around a WGS 84 point,
    in LAYERS order. Each overview tile is a cached tile like any other, so
    an area is checked once."""
    n = 2**COVERAGE_ZOOM
    x = int((lon + 180) / 360 * n)
    lat_rad = math.radians(max(min(lat, 85.0), -85.0))
    y = int((1 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2 * n)
    if not is_valid_tile(next(iter(LAYERS)), COVERAGE_ZOOM, x, y):
        return []
    workers = int(_config().get("WORKERS", 6))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        sizes = list(pool.map(lambda layer: _tile_in_thread(layer, COVERAGE_ZOOM, x, y), LAYERS))
    return [layer for layer, size in zip(LAYERS, sizes) if size > BLANK_TILE_BYTES]


def _tile_in_thread(layer: str, z: int, x: int, y: int) -> int:
    # A worker thread opens its own connection to the database cache:
    # close it, so the pool does not leak one per call.
    try:
        return len(tile(layer, z, x, y) or b"")
    finally:
        connections.close_all()


def tile(layer: str, z: int, x: int, y: int) -> bytes | None:
    """The 512 px JPEG tile, or None for an unknown layer, a zoom outside the
    allowed range, or a tile outside Sweden."""
    if not is_valid_tile(layer, z, x, y):
        return None
    config = _config()
    if not config.get("BASE_URL"):
        raise OrthophotoConfigurationError("Historical orthophotos are not configured.")
    # "1960" and "1975" keep the keys their tiles were cached under.
    return cache_singleflight(
        f"ortofoto:tile:v2:{layer}:{z}:{x}:{y}",
        int(config.get("CACHE_SECONDS", 60 * 60 * 24 * 365)),
        lambda: _fetch_tile(layer, z, x, y, config),
    )

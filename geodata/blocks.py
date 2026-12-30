"""Fixed map blocks that all stored map data is cut into.

A block is one Web Mercator tile at ``BLOCK_ZOOM``. Every detail tile the map
asks for at that zoom or deeper lies inside exactly one block, and two places
next to each other share the blocks they overlap instead of each storing its
own copy. A tile's width shrinks with cos(latitude): at zoom 11 a block is
about 9.8 km wide at 60°N and 7.6 km at 67°N (zoom 12 would be half that).
"""

from dataclasses import dataclass
from math import atan, cos, degrees, floor, log, pi, radians, sinh, tan

BLOCK_ZOOM = 11

# Web Mercator cannot represent the poles; clamp like every tile scheme does.
_MAX_LATITUDE = 85.05112878


@dataclass(frozen=True, order=True)
class Block:
    x: int
    y: int

    @property
    def id(self) -> str:
        return f"{BLOCK_ZOOM}-{self.x}-{self.y}"

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        """WGS 84 (min_lon, min_lat, max_lon, max_lat) of this block."""
        min_lon, max_lat = _tile_corner(self.x, self.y)
        max_lon, min_lat = _tile_corner(self.x + 1, self.y + 1)
        return (min_lon, min_lat, max_lon, max_lat)

    @classmethod
    def from_id(cls, block_id: str) -> "Block":
        zoom, x, y = (int(part) for part in block_id.split("-"))
        if zoom != BLOCK_ZOOM:
            raise ValueError(f"Block {block_id} is not at zoom {BLOCK_ZOOM}.")
        return cls(x, y)


def _tile_corner(x: int, y: int) -> tuple[float, float]:
    n = 2 ** BLOCK_ZOOM
    lon = x / n * 360.0 - 180.0
    lat = degrees(atan(sinh(pi * (1 - 2 * y / n))))
    return lon, lat


def _tile_xy(lon: float, lat: float) -> tuple[int, int]:
    n = 2 ** BLOCK_ZOOM
    lat = max(-_MAX_LATITUDE, min(_MAX_LATITUDE, lat))
    x = floor((lon + 180.0) / 360.0 * n)
    lat_rad = radians(lat)
    y = floor((1 - log(tan(lat_rad) + 1 / cos(lat_rad)) / pi) / 2 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def blocks_for_bbox(bbox: tuple[float, float, float, float]) -> list[Block]:
    """Every block that intersects a WGS 84 bbox."""
    min_lon, min_lat, max_lon, max_lat = bbox
    min_x, max_y = _tile_xy(min_lon, min_lat)
    max_x, min_y = _tile_xy(max_lon, max_lat)
    return [Block(x, y) for x in range(min_x, max_x + 1) for y in range(min_y, max_y + 1)]


def padded_bbox(geometry: dict, buffer_metres: float) -> tuple[float, float, float, float]:
    """A GeoJSON geometry's bounding box grown by ``buffer_metres`` on every side."""
    from shapely.geometry import shape

    min_lon, min_lat, max_lon, max_lat = shape(geometry).bounds
    lat_pad = buffer_metres / 110_574
    lon_pad = buffer_metres / (111_320 * max(cos(radians((min_lat + max_lat) / 2)), 0.01))
    return (min_lon - lon_pad, min_lat - lat_pad, max_lon + lon_pad, max_lat + lat_pad)


def bbox_area_km2(bbox: tuple[float, float, float, float]) -> float:
    """Approximate ground area of a WGS 84 bbox (equirectangular, fine at map scale)."""
    min_lon, min_lat, max_lon, max_lat = bbox
    mid_lat = radians((min_lat + max_lat) / 2)
    width_km = (max_lon - min_lon) * 111.320 * cos(mid_lat)
    height_km = (max_lat - min_lat) * 110.574
    return max(width_km, 0.0) * max(height_km, 0.0)

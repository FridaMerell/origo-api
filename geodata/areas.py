"""Which blocks an area needs, the size limit, and queueing their fetch."""

from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone

from geodata import storage
from geodata.blocks import Block, bbox_area_km2, blocks_for_bbox, padded_bbox

# A queued or running block not touched for this long lost its worker.
STALE_ACTIVE_AFTER = timedelta(minutes=30)


class AreaTooLarge(ValueError):
    """The padded area is larger than GEODATA["MAX_AREA_KM2"]."""


def area_bbox(geometry: dict) -> tuple[float, float, float, float]:
    return padded_bbox(geometry, settings.GEODATA["BUFFER_METRES"])


def check_area(geometry: dict) -> None:
    """Refuse an area whose padded bounding box is over the size limit."""
    limit = settings.GEODATA["MAX_AREA_KM2"]
    area = bbox_area_km2(area_bbox(geometry))
    if area > limit:
        raise AreaTooLarge(
            f"Platsen är för stor för kartan: {area:.0f} km² med marginal, högst {limit:.0f} km²."
        )


def blocks_for_area(geometry: dict) -> list[Block]:
    return blocks_for_bbox(area_bbox(geometry))


def _is_active(state: dict) -> bool:
    if state.get("status") not in (storage.PENDING, storage.RUNNING):
        return False
    updated_at = datetime.fromisoformat(state["updated_at"])
    return timezone.now() - updated_at < STALE_ACTIVE_AFTER


def enqueue_blocks(blocks: list[Block], *, force: bool = False) -> int:
    """Queue a fetch for every block that lacks data, or for all of them when ``force``.

    A block already queued or being fetched is left alone. Returns how many
    blocks were queued.
    """
    from geodata.tasks import fetch_block

    queued = 0
    for block in blocks:
        state = storage.read_state(block.id) or {}
        if state and _is_active(state):
            continue
        if not force and state.get("status") == storage.READY:
            continue
        storage.write_state(block.id, status=storage.PENDING, error="")
        fetch_block.enqueue(block.id)
        queued += 1
    return queued

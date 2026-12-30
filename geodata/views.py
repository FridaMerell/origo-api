"""Map block listing and the stored block files."""

from django.conf import settings
from django.http import FileResponse, Http404
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from geodata import storage
from geodata.blocks import Block, blocks_for_bbox

# A version's files never change (see storage), so browsers may keep them.
IMMUTABLE = "private, max-age=31536000, immutable"


def _parse_bbox(raw: str | None) -> tuple[float, float, float, float] | None:
    try:
        values = tuple(float(part) for part in (raw or "").split(","))
    except ValueError:
        return None
    if len(values) != 4:
        return None
    min_lon, min_lat, max_lon, max_lat = values
    if not (-180 <= min_lon < max_lon <= 180 and -90 <= min_lat < max_lat <= 90):
        return None
    return values


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def blocks(request):
    """Stored and queued blocks intersecting ``bbox`` (min_lon,min_lat,max_lon,max_lat).

    Blocks nobody has asked for are left out. A block keeps its last good
    ``version`` while a reload is pending, running or has failed.
    """
    bbox = _parse_bbox(request.query_params.get("bbox"))
    if bbox is None:
        return Response({"detail": "Ogiltig bbox."}, status=status.HTTP_400_BAD_REQUEST)
    candidates = blocks_for_bbox(bbox)
    if len(candidates) > settings.GEODATA["MAX_BLOCKS_PER_REQUEST"]:
        return Response({"detail": "Kartutsnittet är för stort."}, status=status.HTTP_400_BAD_REQUEST)

    results = []
    for block in candidates:
        state = storage.read_state(block.id)
        if state is None:
            continue
        results.append({
            "id": block.id,
            "bbox": block.bbox,
            "status": state["status"],
            "version": state["version"],
            "fetched_at": state["fetched_at"],
            "error": state["error"],
        })
    return Response({"blocks": results}, headers={"Cache-Control": "no-store"})


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def block_file(request, block_id: str, version: int, source: str):
    """One source of one block version, sent as the stored gzip bytes."""
    from tempus.services.locale_sources import SOURCES

    try:
        Block.from_id(block_id)
    except ValueError as exc:
        raise Http404 from exc
    if source not in {item.key for item in SOURCES}:
        raise Http404
    path = storage.data_file(block_id, version, source)
    if not path.is_file():
        raise Http404
    response = FileResponse(path.open("rb"), content_type="application/gzip")
    response["Cache-Control"] = IMMUTABLE
    return response

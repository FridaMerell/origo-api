"""Background tasks for the app-agnostic historical sources."""

import logging
from datetime import timedelta

from django.utils import timezone
from django_tasks import task

logger = logging.getLogger(__name__)

# Lantmäteriet adds no sheets to these closed series; a monthly read only
# picks up a changed file layout.
SHEET_INDEX_REFRESH_INTERVAL = timedelta(days=30)
# Reading the index lists every folder on the FTP server: a few minutes.
INDEX_WAIT = timedelta(minutes=15)


@task()
def refresh_historical_sheet_index():
    """Read the sheet index of every series and remove what tasks that died
    mid-sheet left on the volume, then reschedule (also after a failure, so
    the chain does not end). While another task reads the index, this one
    reads nothing."""
    from origo.services import lantmateriet_kartblad

    try:
        removed = lantmateriet_kartblad.remove_leftovers()
        counts = lantmateriet_kartblad.refresh_index()
        logger.info("refresh_historical_sheet_index: %s, %s leftovers removed", counts, removed)
    finally:
        refresh_historical_sheet_index.using(
            run_after=timezone.now() + SHEET_INDEX_REFRESH_INTERVAL
        ).enqueue()


@task()
def build_historical_sheet_index():
    """Read the sheet index once. Event-driven: enqueued by the map when the
    index is missing or of an old layout, e.g. on a new storage volume, so
    that it does not wait for the monthly chain above, which keeps it current."""
    from origo.services import lantmateriet_kartblad

    counts = lantmateriet_kartblad.refresh_index()
    logger.info("build_historical_sheet_index: %s", counts)


@task()
def prepare_historical_sheet(series: str, edition_id: str, on_demand: bool = False):
    """Store one edition of a historical map sheet: its copy (fetched only
    when none is stored) and its tiles. Event-driven: enqueued by
    ``preload_historical_sheets`` and, on_demand, by the map's status for
    the sheets it shows (skipped when no view shows them any longer)."""
    from origo.services import lantmateriet_kartblad

    if lantmateriet_kartblad.prepare_sheet(series, edition_id, on_demand=on_demand):
        logger.info("prepare_historical_sheet: %s %s", series, edition_id)


@task()
def preload_historical_sheets(lon: float, lat: float):
    """Queue the historical map sheets around one point that are not stored
    yet. Event-driven: enqueued when a house is saved, and by the daily
    preload of every house."""
    from origo.services import lantmateriet_kartblad

    try:
        queued = lantmateriet_kartblad.preload_around(lon, lat)
    except lantmateriet_kartblad.SheetIndexNotReadyError:
        # Another task is reading the index: try again when it should be done.
        preload_historical_sheets.using(run_after=timezone.now() + INDEX_WAIT).enqueue(lon, lat)
        return
    logger.info("preload_historical_sheets: %s,%s %s", lon, lat, queued)

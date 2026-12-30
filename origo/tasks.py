"""Background tasks for the app-agnostic historical sources."""

import logging
from datetime import timedelta

from django.utils import timezone
from django_tasks import task

logger = logging.getLogger(__name__)

# Lantmäteriet adds no sheets to these closed series; a monthly read only
# picks up a changed file layout.
SHEET_INDEX_REFRESH_INTERVAL = timedelta(days=30)


@task()
def refresh_historical_sheet_index():
    """Read the sheet index of Häradsekonomiska and Ekonomiska kartan, then
    reschedule (also after a failure, so the chain does not end)."""
    from origo.services import lantmateriet_kartblad

    try:
        counts = lantmateriet_kartblad.refresh_index()
        logger.info("refresh_historical_sheet_index: %s", counts)
    finally:
        refresh_historical_sheet_index.using(
            run_after=timezone.now() + SHEET_INDEX_REFRESH_INTERVAL
        ).enqueue()


@task()
def build_historical_sheet_index():
    """Read the sheet index once. Event-driven: enqueued by the map when the
    index is missing, e.g. on a new storage volume, so that it does not wait
    for the monthly chain above, which keeps it current."""
    from origo.services import lantmateriet_kartblad

    counts = lantmateriet_kartblad.refresh_index()
    logger.info("build_historical_sheet_index: %s", counts)


@task()
def prepare_historical_sheet(series: str, sheet_id: str):
    """Fetch one historical map sheet and store its tiled copy. Event-driven:
    enqueued by the map when a view needs the sheet."""
    from origo.services import lantmateriet_kartblad

    if lantmateriet_kartblad.prepare_sheet(series, sheet_id):
        logger.info("prepare_historical_sheet: %s %s", series, sheet_id)

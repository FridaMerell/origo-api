"""Background tasks for Verso."""

import logging
from datetime import timedelta

from django.utils import timezone
from django_tasks import task

logger = logging.getLogger(__name__)

# A daily round picks up sheets whose fetch failed and editions the index
# has gained; a house that is saved is preloaded at once (verso.signals).
MAP_SHEET_PRELOAD_INTERVAL = timedelta(days=1)


@task()
def preload_house_map_sheets():
    """Queue the historical map sheets around every house that has a place,
    then reschedule (also after a failure, so the chain does not end)."""
    from origo.tasks import preload_historical_sheets
    from verso.models import House

    try:
        points = House.objects.filter(lat__isnull=False, lng__isnull=False).values_list("lng", "lat")
        for lng, lat in points:
            preload_historical_sheets.enqueue(float(lng), float(lat))
    finally:
        preload_house_map_sheets.using(run_after=timezone.now() + MAP_SHEET_PRELOAD_INTERVAL).enqueue()

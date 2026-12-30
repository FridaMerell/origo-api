"""Signals for Verso."""

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from verso.models import House


@receiver(post_save, sender=House)
def preload_map_sheets_for_house(sender, instance: House, **kwargs):
    """A house with a place gets the historical map sheets around it
    prepared in the background, before anyone opens the map. Queuing is
    cheap when nothing is missing: stored and queued sheets are skipped."""
    if instance.lat is None or instance.lng is None:
        return
    from origo.tasks import preload_historical_sheets

    lon, lat = float(instance.lng), float(instance.lat)
    transaction.on_commit(lambda: preload_historical_sheets.enqueue(lon, lat))

"""Fyller i ``taken_on`` för Sigishunds bilder ur EXIF i filerna på volymen.

Bara bilder utan datum läses, så kommandot kan köras igen och fortsätter där
det slutade. Ur varje fil läses bara början, fram till tagningsdatumet.
"""

import datetime

import exifread
from django.core.management.base import BaseCommand, CommandError

from origo.files import _NotConfigured, _path_for
from sigishund.models import SiggePhoto

BATCH = 100
# Datumet bilden togs, och annars när filen senast ändrades av kameran.
TAGS = ("EXIF DateTimeOriginal", "Image DateTime")


def taken_on_from(handle):
    """Dagen ur filens EXIF, eller None när filen inte har något giltigt datum."""
    tags = exifread.process_file(handle, details=False, stop_tag="DateTimeOriginal")
    for name in TAGS:
        value = str(tags.get(name, "")).strip()
        try:
            day = datetime.datetime.strptime(value[:10], "%Y:%m:%d").date()
        except ValueError:
            continue
        # Kameror utan inställd klocka skriver 1970 eller nollor.
        if day.year >= 1990:
            return day
    return None


class Command(BaseCommand):
    help = "Läser tagningsdatumet ur EXIF för Sigishunds bilder som saknar det."

    def handle(self, *args, **options):
        dated = undated = 0
        failed = []
        last = 0
        while True:
            # Efter id, så att bilder som saknar datum i filen inte läses om i samma körning.
            batch = list(
                SiggePhoto.objects.filter(taken_on__isnull=True, pk__gt=last).order_by("pk")[:BATCH]
            )
            if not batch:
                break
            last = batch[-1].pk
            changed = []
            for photo in batch:
                try:
                    path = _path_for(photo.path)
                    if path is None:
                        raise FileNotFoundError("nyckeln pekar inte på en fil på volymen")
                    with path.open("rb") as handle:
                        day = taken_on_from(handle)
                except _NotConfigured:
                    raise CommandError("ORIGO_STORAGE_ROOT är inte satt.")
                except Exception as exc:  # noqa: BLE001 - en trasig fil ska inte stoppa de andra
                    failed.append(f"{photo.pk} {photo.path}: {exc}")
                    continue
                if day is None:
                    undated += 1
                else:
                    photo.taken_on = day
                    changed.append(photo)
            SiggePhoto.objects.bulk_update(changed, ["taken_on"])
            dated += len(changed)
            self.stdout.write(f"… {dated} med datum hittills")

        self.stdout.write(self.style.SUCCESS(f"{dated} bilder fick datum."))
        self.stdout.write(f"{undated} bilder har inget datum i filen.")
        if failed:
            self.stdout.write(self.style.WARNING(f"{len(failed)} filer gick inte att läsa:"))
            for line in failed:
                self.stdout.write(f"  {line}")

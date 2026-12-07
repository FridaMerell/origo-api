"""Sound recordings, stored in R2, that can be identified after upload."""

import uuid

from django.conf import settings
from django.db import models

from .checklists import Observation
from .species import Species


class Recording(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="tempus_recordings")
    # Path of the sound file in R2, under tempus/<user id>/recordings/.
    url = models.CharField(max_length=2000)
    # Empty until the recording has been identified.
    species = models.ForeignKey(Species, on_delete=models.PROTECT, null=True, blank=True, related_name="recordings")
    observation = models.ForeignKey(Observation, on_delete=models.SET_NULL, null=True, blank=True, related_name="recordings")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self):
        return f"{self.species or 'Oidentifierad'} ({self.created_at:%Y-%m-%d %H:%M})"

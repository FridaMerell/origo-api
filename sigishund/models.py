"""Photos of Sigge, shared by every signed-in user, and his many nicknames."""

from django.conf import settings
from django.db import models


class SiggePhoto(models.Model):
    """One photo of Sigge. The files live in R2; only their paths are kept here."""

    path = models.CharField(max_length=2000)
    thumbnail_path = models.CharField(max_length=2000)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sigishund_photos",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # Dagen bilden togs, ur filens EXIF; null när filen inte säger det.
    taken_on = models.DateField(null=True, blank=True)
    # The last day the photo was the day's photo; null until it has been.
    last_featured_on = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.path


class Nickname(models.Model):
    """One of Sigge's nicknames; the day's photo is shown under one of them."""

    name = models.CharField(max_length=100, unique=True)
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sigishund_nicknames",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return self.name

"""User-facing notifications across the project's product areas."""

from django.db import models

from .identity import User


class Notification(models.Model):
    # From Origo itself rather than one app: shown in every app.
    ORIGO = "origo"
    DOMAIN_CHOICES = [
        (ORIGO, "Origo"),
        ("verso", "Verso"),
        ("flux", "Flux"),
        ("tempus", "Tempus"),
        ("apsis", "Apsis"),
        ("caelus", "Caelus"),
        ("sigishund", "Sigishund"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    domain = models.CharField(max_length=20, choices=DOMAIN_CHOICES)
    message = models.TextField()
    # Where the notification leads; blank opens the app it belongs to.
    url = models.URLField(max_length=500, blank=True)
    # En bild som push-notisen visar, där webbläsaren kan; tom ger ingen bild.
    image_url = models.URLField(max_length=2000, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="sent_notifications")

    def __str__(self):
        return f"[{self.domain}] Notification for {self.user}: {self.message}"

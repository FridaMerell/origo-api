"""Background tasks for the sigishund app."""

import logging

from django.conf import settings
from django.urls import reverse
from django_tasks import task

from sigishund import daily

logger = logging.getLogger(__name__)

MESSAGE = "Dagens bild"
DOMAIN = "sigishund"


def daily_notification(photo, day):
    """Meddelande, länk och bild för notisen om ``day``s bild.

    Dagens smeknamn är första raden, som blir push-notisens rubrik, och
    "Dagens bild" texten under. Länken öppnar bilden stor på startsidan. Bilden
    är miniatyren på filvolymen, som läses utan inloggning; utan PUBLIC_API_URL
    skickas ingen bild.
    """
    from accounts.push import tenant_root_url

    nickname = daily.nickname_for(day)
    message = f"{nickname}\n{MESSAGE}" if nickname else MESSAGE
    url = f"{tenant_root_url(DOMAIN)}?bild={photo.pk}"
    image_url = (
        f"{settings.PUBLIC_API_URL}{reverse('stored-file', args=[photo.thumbnail_path])}"
        if settings.PUBLIC_API_URL
        else ""
    )
    return {"message": message, "url": url, "image_url": image_url}


@task()
def send_daily_photo():
    """Pick the day's photo and tell every active user at eight in the morning.

    Self-scheduling: each run re-enqueues itself for the next morning. A run
    that is retried the same day keeps the photo already picked and notifies
    nobody twice. Without any photos nobody is notified.
    """
    from accounts.models import Notification, User

    today = daily.local_today()
    photo = daily.pick_photo(today)
    created = 0
    if photo is not None:
        # Sigishunds enda notiser är dagens bild, så en notis i dag betyder att användaren redan fått den.
        already = set(
            Notification.objects.filter(domain=DOMAIN, created_at__date__gte=today).values_list(
                "user_id", flat=True
            )
        )
        fields = daily_notification(photo, today)
        for user in User.objects.filter(is_active=True).exclude(pk__in=already):
            # One at a time: the post_save signal sends each one as a web push.
            Notification.objects.create(user=user, domain=DOMAIN, **fields)
            created += 1

    logger.info("send_daily_photo: created %d notification(s)", created)
    send_daily_photo.using(run_after=daily.next_daily_run()).enqueue()
    return {"photo": photo.pk if photo else None, "created": created}

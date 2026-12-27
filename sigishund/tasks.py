"""Background tasks for the sigishund app."""

import logging

from django_tasks import task

from sigishund import daily

logger = logging.getLogger(__name__)

MESSAGE = "Dagens bild"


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
        already = set(
            Notification.objects.filter(
                domain="sigishund", message=MESSAGE, created_at__date__gte=today
            ).values_list("user_id", flat=True)
        )
        for user in User.objects.filter(is_active=True).exclude(pk__in=already):
            # One at a time: the post_save signal sends each one as a web push.
            Notification.objects.create(user=user, domain="sigishund", message=MESSAGE)
            created += 1

    logger.info("send_daily_photo: created %d notification(s)", created)
    send_daily_photo.using(run_after=daily.next_daily_run()).enqueue()
    return {"photo": photo.pk if photo else None, "created": created}

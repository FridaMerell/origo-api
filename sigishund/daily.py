"""The day's photo of Sigge and the nickname it is shown under."""

import datetime
from zoneinfo import ZoneInfo

from django.db.models import F
from django.utils import timezone

from sigishund.models import Nickname, SiggePhoto

TIME_ZONE = ZoneInfo("Europe/Stockholm")
# The local hour the day's photo is picked and announced.
DAILY_HOUR = 8


def local_today(now=None):
    return (now or timezone.now()).astimezone(TIME_ZONE).date()


def next_daily_run(now=None):
    """Return the next ``DAILY_HOUR`` o'clock in Stockholm."""
    local_now = (now or timezone.now()).astimezone(TIME_ZONE)
    next_run = local_now.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    if next_run <= local_now:
        next_run += datetime.timedelta(days=1)
    return next_run


def current_photo():
    """The most recently featured photo: today's after eight, yesterday's before."""
    return (
        SiggePhoto.objects.filter(last_featured_on__isnull=False)
        .order_by("-last_featured_on", "-pk")
        .first()
    )


def pick_photo(day):
    """Make a photo ``day``'s photo and return it, or None when there are none.

    Picks at random among the photos never shown, or else among those shown
    longest ago, so no photo comes back before every other one has been shown.
    A photo already picked for ``day`` is returned as it is.
    """
    already = SiggePhoto.objects.filter(last_featured_on=day).first()
    if already is not None:
        return already
    if not SiggePhoto.objects.exists():
        return None
    oldest = (
        SiggePhoto.objects.order_by(F("last_featured_on").asc(nulls_first=True))
        .values_list("last_featured_on", flat=True)
        .first()
    )
    candidates = (
        SiggePhoto.objects.filter(last_featured_on__isnull=True)
        if oldest is None
        else SiggePhoto.objects.filter(last_featured_on=oldest)
    )
    photo = candidates.order_by("?").first()
    photo.last_featured_on = day
    photo.save(update_fields=["last_featured_on"])
    return photo


def nickname_for(day):
    """The nickname of ``day``: the same for everyone all day, a new one each day."""
    names = list(Nickname.objects.order_by("pk").values_list("name", flat=True))
    if not names:
        return None
    return names[day.toordinal() % len(names)]

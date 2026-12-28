"""Background tasks for account-level notifications."""

import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django_tasks import task

from accounts.models import Notification, User
from accounts.push import (
    build_notification_payload,
    send_payload_to_user,
    send_payload_to_user_devices,
)


logger = logging.getLogger(__name__)


def _send_resend_email(*, recipient, subject, text, html, idempotency_key):
    if not settings.RESEND_API_KEY or not settings.RESEND_FROM_EMAIL:
        return {"sent": False, "reason": "resend_not_configured"}

    response = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {settings.RESEND_API_KEY}",
            "Idempotency-Key": idempotency_key,
            "User-Agent": "origo-notifications/1.0",
        },
        json={
            "from": settings.RESEND_FROM_EMAIL,
            "to": [recipient],
            "subject": subject,
            "text": text,
            "html": html,
        },
        timeout=10,
    )
    if not response.ok:
        try:
            error = response.json().get("message", response.text)
        except ValueError:
            error = response.text
        logger.error("Resend rejected notification email: %s", error)
        return {"sent": False, "reason": f"resend_error: {error}"}
    return {"sent": True, "resend_id": response.json().get("id")}


def _email_content(notification, template_key, context):
    context = {
        "app_name": notification.get_domain_display(),
        "notification_message": notification.message,
        "notification_url": notification.url,
        "recipient_name": notification.user.get_short_name() or notification.user.username,
        **(context or {}),
    }
    if template_key == "flux_deadline":
        subject = f"Deadline idag: {context['task_title']}"
        preheader = f"{context['task_title']} i {context['project_name']} har deadline idag."
    elif template_key == "tempus_season":
        species_count = len(context["species_names"])
        subject = (
            f"Säsongsstart om 7–14 dagar: {context['species_names'][0]}"
            if species_count == 1
            else f"Säsongsstart om 7–14 dagar för {species_count} följda arter"
        )
        preheader = "En säsongsnotifikation från Tempus."
    elif template_key == "tempus_first_observation":
        subject = f"{context['species_name']} rapporterad i Artportalen"
        preheader = notification.message.splitlines()[0]
        template_key = "generic"
    elif template_key == "apsis_weekly":
        subject = "Här är veckans absid"
        preheader = notification.message.splitlines()[0]
        template_key = "generic"
    elif template_key == "announcement":
        subject, _, text = notification.message.partition("\n")
        text = text.strip()
        preheader = text.splitlines()[0] if text else subject
        context.update(heading=subject, notification_message=text)
        template_key = "generic"
    else:
        template_key = "generic"
        subject = f"Ny notifikation från {context['app_name']}"
        preheader = notification.message.splitlines()[0]

    context.update(email_title=subject, preheader=preheader)
    text = render_to_string(f"accounts/email/{template_key}.txt", context).strip()
    html = render_to_string(f"accounts/email/{template_key}.html", context)
    return subject, text, html


def send_notification_email_now(notification_pk, template_key="generic", context=None):
    """Send one existing in-app notification through Resend."""
    notification = (
        Notification.objects.select_related("user", "sent_by")
        .filter(pk=notification_pk)
        .first()
    )
    if notification is None:
        return {"sent": False, "reason": "notification_not_found"}
    if not notification.user.email:
        return {"sent": False, "reason": "recipient_has_no_email"}
    # Push only reaches the app the notification belongs to, so a subscription
    # in another app does not stand in for the email. Origo's own notifications
    # are pushed whichever app the subscription is in.
    subscriptions = notification.user.push_subscriptions.filter(is_active=True)
    if notification.domain != Notification.ORIGO:
        subscriptions = subscriptions.filter(tenant=notification.domain)
    if subscriptions.exists():
        return {"sent": False, "reason": "active_push_subscription"}
    subject, text, html = _email_content(notification, template_key, context)
    result = _send_resend_email(
        recipient=notification.user.email,
        subject=subject,
        text=text,
        html=html,
        idempotency_key=f"notification-email-{notification.pk}",
    )
    if not result["sent"]:
        return result
    logger.info(
        "send_notification_email(%s): sent Resend message %s",
        notification.pk,
        result["resend_id"],
    )
    return result


@task()
def send_notification_email(notification_pk, template_key="generic", context=None):
    """Queueable wrapper for delivery of one existing notification."""
    return send_notification_email_now(notification_pk, template_key, context)


@task()
def send_web_push_for_notification(notification_pk):
    """Push one existing in-app notification to the recipient's browsers."""
    notification = (
        Notification.objects.select_related("user").filter(pk=notification_pk).first()
    )
    if notification is None:
        return {"sent": 0, "reason": "notification_not_found"}
    payload = build_notification_payload(notification)
    if notification.domain == Notification.ORIGO:
        sent, dead = send_payload_to_user_devices(notification.user, payload)
    else:
        sent, dead = send_payload_to_user(
            notification.user, payload, tenant=notification.domain
        )
    return {"sent": sent, "dead": dead}


@task()
def send_announcement(
    *, domain, title, text, url, send_email, sent_by_pk, recipient_pk=None
):
    """Notify every active user of an announcement written in the admin.

    With ``recipient_pk``, only that user (the admin's test to themselves). The
    notifications are created in one transaction, and pushes and emails are
    queued only once it commits, so a failure leaves nothing half sent.
    """
    users = User.objects.filter(is_active=True)
    if recipient_pk is not None:
        users = users.filter(pk=recipient_pk)

    created = 0
    with transaction.atomic():
        for user in users:
            # One at a time: the post_save signal sends each one as a web push.
            notification = Notification.objects.create(
                user=user,
                domain=domain,
                message=f"{title}\n\n{text}",
                url=url,
                sent_by_id=sent_by_pk,
            )
            created += 1
            if send_email:
                transaction.on_commit(
                    lambda pk=notification.pk: send_notification_email.enqueue(
                        pk, "announcement"
                    )
                )
    logger.info("send_announcement: created %d notification(s)", created)
    return {"created": created}


# How long a sent announcement's key is remembered, to stop it going out twice.
ANNOUNCEMENT_KEY_TIMEOUT = 86_400


def queue_announcement(key, **announcement):
    """Queue an announcement to every active user, once per ``key``.

    Returns false when the key has already been sent, as after a double click.
    """
    cache_key = f"announcement-{key}"
    if not cache.add(cache_key, True, ANNOUNCEMENT_KEY_TIMEOUT):
        return False
    try:
        send_announcement.enqueue(**announcement)
    except Exception:
        cache.delete(cache_key)
        raise
    return True


WEB_PUSH_DEAD_RETENTION = timedelta(days=30)
WEB_PUSH_PURGE_INTERVAL = timedelta(days=1)


@task()
def purge_dead_web_push_subscriptions():
    """Delete deactivated push subscriptions past their retention, then reschedule.

    Self-scheduling: each run re-enqueues itself ``WEB_PUSH_PURGE_INTERVAL``
    later, so enqueueing it once (e.g. after deploy) keeps it running. Extra
    enqueues are harmless - a run only deletes and reschedules.
    """
    from accounts.models import WebPushSubscription

    cutoff = timezone.now() - WEB_PUSH_DEAD_RETENTION
    deleted, _ = WebPushSubscription.objects.filter(
        is_active=False, created_at__lt=cutoff
    ).delete()
    logger.info("purge_dead_web_push_subscriptions: deleted %d row(s)", deleted)

    purge_dead_web_push_subscriptions.using(
        run_after=timezone.now() + WEB_PUSH_PURGE_INTERVAL
    ).enqueue()

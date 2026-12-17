"""Celery tasks of the API."""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task
from django.core.cache import cache

from firefighter.api.incident_declaration import (
    needs_channel_or_ticket,
    open_channel_and_ticket,
)
from firefighter.incidents.models.incident import Incident

logger = logging.getLogger(__name__)

FOLLOW_UP_LOCK_TIMEOUT = 10 * 60
"""Seconds during which a second run for the same incident does nothing."""
FOLLOW_UP_RETRY_DELAY = 60
FOLLOW_UP_MAX_RETRIES = 3


@shared_task(
    name="api.open_incident_channel_and_ticket",
    bind=True,
    max_retries=FOLLOW_UP_MAX_RETRIES,
    default_retry_delay=FOLLOW_UP_RETRY_DELAY,
)
def open_incident_channel_and_ticket(self: Any, incident_id: int) -> None:
    """Open the Slack channel and the Jira ticket of an incident declared through the API.

    Queued once the incident is committed, so that the caller has its answer whatever Slack
    and Jira do, and no web worker waits for them. It can run any number of times: a step
    already done is skipped. It runs again, a few times, when a step is still missing, and
    the route queues it again when a later call finds the incident incomplete.

    The Jira ticket of an incident that needs a channel waits for the channel, so that the
    two are linked; on the last run it is opened even without the channel.
    """
    lock = f"api_incident_follow_up:{incident_id}"
    # Two runs close together (the first one, and one queued by a retry of the caller)
    # must open one channel and one ticket.
    if not cache.add(lock, value=True, timeout=FOLLOW_UP_LOCK_TIMEOUT):
        logger.info("Follow-up of incident #%s already running", incident_id)
        return
    final_attempt = self.request.retries >= FOLLOW_UP_MAX_RETRIES
    try:
        incident = Incident.objects.get(pk=incident_id)
        open_channel_and_ticket(incident, final_attempt=final_attempt)
        still_missing = needs_channel_or_ticket(Incident.objects.get(pk=incident_id))
    finally:
        cache.delete(lock)

    if still_missing:
        if final_attempt:
            logger.error(
                f"Incident #{incident_id} declared through the API is still without its Slack channel or its Jira ticket after {FOLLOW_UP_MAX_RETRIES} retries"
            )
            return
        raise self.retry()

"""Celery task repeating, then escalating, the call for a Commander.

An incident declared by a machine through the API has no Commander: its creator is a service
user, which holds no role (see ADR-0002). When its channel opens, FireFighter asks the invited
responders to take the role (`call_for_a_commander`). This task takes it from there, for as long
as nobody has:

- it repeats the call every `FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES`, for
  `FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES`;
- it escalates once, after `FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES` (or the P1 delay): a
  message in the channel and, when a PagerDuty service is configured, a notification of the
  on-call.

It stops as soon as someone takes the role, when the incident is mitigated or closed, or when
it is lowered to P4 or P5, which need no Commander. Unlike
the other reminders it runs at any hour: an incident without an owner does not wait for the
office to open.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.models.incident import Incident

if TYPE_CHECKING:
    from datetime import datetime

    from firefighter.slack.models import Message

if settings.ENABLE_SLACK:
    from firefighter.slack.messages.slack_messages import (
        SlackMessageIncidentCommanderCall,
        SlackMessageIncidentCommanderCallEscalation,
        SlackMessageIncidentCommanderCallReminder,
    )
    from firefighter.slack.models import Message

logger = logging.getLogger(__name__)

HIGHEST_PRIORITY_VALUE = 1
LOWEST_PRIORITY_WITH_A_COMMANDER = 3
"""P1 to P3 are led by a Commander. A P4 or a P5 needs none: it has no channel either."""


def _escalation_delay(incident: Incident) -> timedelta:
    minutes = (
        settings.FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES
        if incident.priority.value == HIGHEST_PRIORITY_VALUE
        else settings.FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES
    )
    return timedelta(minutes=minutes)


def _messages(incident: Incident, *ff_types: str) -> list[Message]:
    return list(
        Message.objects.filter(ff_type__in=ff_types, incident=incident).order_by("ts")
    )


def _notify_oncall(incident: Incident, waiting_for: timedelta) -> bool:
    """Notify the on-call of the configured PagerDuty service. Returns whether it was notified."""
    service_id = settings.FF_COMMANDER_CALL_ONCALL_SERVICE
    if not service_id or not settings.ENABLE_PAGERDUTY:
        return False

    from firefighter.pagerduty.models import PagerDutyService
    from firefighter.pagerduty.tasks.trigger_oncall import trigger_oncall

    service = PagerDutyService.objects.filter(pagerduty_id=service_id).first()
    if service is None:
        logger.error(
            f"FF_COMMANDER_CALL_ONCALL_SERVICE is set to '{service_id}', which is not a known PagerDuty service: the on-call was not notified for incident #{incident.id}"
        )
        return False
    try:
        trigger_oncall(
            oncall_service=service,
            title=f"Incident #{incident.id} has no Commander: {incident.title}",
            details=(
                "This incident was declared automatically and nobody has taken the "
                f"Commander role for {int(waiting_for.total_seconds() // 60)} minutes."
            ),
            # One PagerDuty incident per FireFighter incident, whatever happens here
            incident_key=f"firefighter-no-commander-{incident.id}",
            conference_url=incident.conversation.link,
            incident_id=incident.id,
        )
    except Exception:
        logger.exception(
            f"Could not notify the on-call for incident #{incident.id}, which has no Commander"
        )
        return False
    return True


def _call_again(incident: Incident, now: datetime) -> None:
    """Send what is due for one incident that still has no Commander."""
    calls = _messages(incident, SlackMessageIncidentCommanderCall.id)
    if not calls:
        # The call was never made: not an incident this task follows
        return
    waiting_for = now - calls[0].ts

    escalation_delay = _escalation_delay(incident)
    escalated = bool(
        _messages(incident, SlackMessageIncidentCommanderCallEscalation.id)
    )
    if escalation_delay and waiting_for >= escalation_delay and not escalated:
        oncall_notified = _notify_oncall(incident, waiting_for)
        incident.conversation.send_message_and_save(
            SlackMessageIncidentCommanderCallEscalation(
                incident, waiting_for, oncall_notified=oncall_notified
            )
        )
        logger.info(
            f"Escalated incident #{incident.id}, without a Commander for {waiting_for} (on-call notified: {oncall_notified})"
        )
        return

    reminder_interval = timedelta(
        minutes=settings.FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES
    )
    reminder_duration = timedelta(
        minutes=settings.FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES
    )
    if not reminder_interval or waiting_for >= reminder_duration:
        return
    last_message = _messages(
        incident,
        SlackMessageIncidentCommanderCall.id,
        SlackMessageIncidentCommanderCallReminder.id,
        SlackMessageIncidentCommanderCallEscalation.id,
    )[-1]
    if now - last_message.ts >= reminder_interval:
        incident.conversation.send_message_and_save(
            SlackMessageIncidentCommanderCallReminder(incident, waiting_for)
        )
        logger.info(
            f"Called again for a Commander on incident #{incident.id}, without one for {waiting_for}"
        )


@shared_task(name="slack.call_for_commander")
def call_for_commander() -> None:
    """Repeat or escalate the call for a Commander, on every open incident that has none."""
    if not settings.ENABLE_SLACK:
        return
    now = timezone.now()
    # Past this, the reminders are over and the escalation is done
    lookback = timedelta(
        minutes=max(
            settings.FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES,
            settings.FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES,
            settings.FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES,
        )
        + 60
    )
    # Counted from the call, not from the declaration: the channel of an incident, and the
    # call with it, can come long after, when a P4 or a P5 is escalated to P1-P3.
    recently_called = Message.objects.filter(
        ff_type=SlackMessageIncidentCommanderCall.id, ts__gte=now - lookback
    ).values("incident_id")
    incidents = (
        Incident.objects.filter(
            _status__lt=IncidentStatus.MITIGATED,
            conversation__isnull=False,
            id__in=recently_called,
            # An incident lowered to P4 or P5 while nobody had taken the role is let go
            priority__value__lte=LOWEST_PRIORITY_WITH_A_COMMANDER,
        )
        .select_related("priority", "incident_category", "conversation")
        .prefetch_related("roles_set__role_type", "roles_set__user__slack_user")
    )
    for incident in incidents:
        if incident.commander is not None:
            continue
        try:
            _call_again(incident, now)
        except Exception:
            logger.exception(
                f"Could not call for a Commander on incident #{incident.id}"
            )

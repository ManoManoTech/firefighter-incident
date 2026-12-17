"""Celery task repeating, then escalating, the call for a Commander.

Any incident of P1 to P3 without a Commander is called for, however it was declared. The usual
case is an incident declared by a machine through the API: its creator is a bot user, which
holds no role (see ADR-0002). When the channel of such an incident opens, FireFighter asks the
invited responders to take the role (`call_for_a_commander`). This task takes it from there,
for as long as nobody has:

- it makes the call itself when the one of the channel opening could not be posted, once the
  channel opening has had `FIRST_CALL_GRACE_PERIOD` to post it;
- it repeats the call every `FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES`, for
  `FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES`;
- it escalates once, after `FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES` (or the P1 delay): a
  message in the channel and, when a PagerDuty service is configured, a notification of the
  on-call, unless the category of the incident is set not to escalate to the on-call. Only
  the priorities up to `FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY` are escalated, P1 and P2
  by default: nobody is paged for a P3, which is only called for.
- an incident that is never escalated is called for at a slower pace, every
  `FF_COMMANDER_CALL_UNESCALATED_REMINDER_INTERVAL_MINUTES`, and with no end: nothing else
  would ever ask for its Commander. These calls, and the call it makes itself when the one of
  the channel opening is missing, are only made during office hours: an incident that can
  wait does not fill its channel overnight.

Everything is counted from the latest call. An incident lowered to P4 or P5, then raised again,
is called for again and starts over. So is an incident raised from a priority that is not
escalated to one that is, as a P3 raised to P1 or P2: its escalation delay runs from that new
call (`incident_updated_call_for_a_commander_handler`). When that call cannot be posted, it is
recorded as due (`record_call_due`) and this task makes it, as a missing call.

A call or a reminder that Slack refuses is not saved, and the next run would find it still due:
each one is attempted once per interval, whether it could be posted or not.

It stops as soon as someone takes the role, when the incident is mitigated or closed, or when
it is lowered to P4 or P5, which need no Commander. Unlike the other reminders it runs at any
hour for a P1 or a P2: an incident without an owner does not wait for the office to open.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from slack_sdk.errors import SlackApiError

from firefighter.firefighter.utils import is_during_office_hours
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
    from firefighter.slack.models.conversation import ConversationStatus

logger = logging.getLogger(__name__)

INCIDENT_LOCK_TIMEOUT = 5 * 60
"""Seconds during which a second run leaves an incident to the run that is handling it."""
ESCALATION_MARK_TIMEOUT = 24 * 60 * 60
"""Seconds during which an escalation that was attempted is not attempted again."""

FIRST_CALL_GRACE_PERIOD = timedelta(minutes=5)
"""Time the opening of a channel has to post its call, before this task makes the call instead.

The channel is saved before the responders are invited and the call is posted: a run in
between would post the call a second time. Inviting many responders can take a while when
Slack rate-limits the invitations, hence more than the few seconds it usually takes.
"""

UNESCALATED_MISSING_CALL_LOOKBACK = timedelta(days=4)
"""How long a missing call is still made on an incident that is never escalated.

Only made during office hours, it can wait past a night or a long weekend.
"""
MISSING_CALL_RETRY_INTERVAL = timedelta(minutes=15)
"""Time between two attempts at a missing call, when the reminders are disabled."""

HIGHEST_PRIORITY_VALUE = 1
LOWEST_PRIORITY_WITH_A_COMMANDER = 3
"""P1 to P3 are led by a Commander. A P4 or a P5 needs none: it has no channel either."""


def _is_never_escalated(incident: Incident) -> bool:
    return incident.priority.value > settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY


def _escalation_delay(incident: Incident) -> timedelta:
    """Time without a Commander before the escalation. Zero for an incident that is never escalated."""
    if _is_never_escalated(incident):
        return timedelta(0)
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


def _notify_oncall(
    incident: Incident, called_at: datetime, waiting_for: timedelta
) -> bool:
    """Notify the on-call of the configured PagerDuty service. Returns whether it was notified.

    The category is the one of the incident now, at the escalation, not at the call.
    """
    if not incident.incident_category.escalate_to_oncall:
        logger.info(
            f"Incident #{incident.id} has no Commander: the on-call is not notified, its category '{incident.incident_category.name}' is set not to escalate to the on-call"
        )
        return False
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
                "This incident has no Commander: nobody has taken the role for "
                f"{int(waiting_for.total_seconds() // 60)} minutes."
            ),
            # One PagerDuty incident per escalation. PagerDuty rejects a key that an incident
            # still open has: a second escalation of this incident, after it was called for
            # anew, would otherwise notify nobody while the first page is unresolved.
            incident_key=f"firefighter-no-commander-{incident.id}-{int(called_at.timestamp())}",
            conference_url=incident.conversation.link,
            incident_id=incident.id,
        )
    except Exception:
        logger.exception(
            f"Could not notify the on-call for incident #{incident.id}, which has no Commander"
        )
        return False
    return True


def _lookback() -> timedelta:
    """Past this, the reminders are over and the escalation is done."""
    return timedelta(
        minutes=max(
            settings.FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES,
            settings.FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES,
            settings.FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES,
        )
        + 60
    )


def _escalation_mark(incident: Incident, called_at: datetime) -> str:
    """Cache key recording that the escalation of this call was attempted."""
    return f"commander_call_escalated:{incident.id}:{called_at.timestamp()}"


def _escalate(incident: Incident, called_at: datetime, waiting_for: timedelta) -> bool:
    """Notify the on-call and say so in the channel, once for this call.

    The attempt is recorded before anything is sent: if the message cannot be posted after
    the on-call was notified, the next runs must not notify the on-call again.
    Returns whether this run escalated, False when another one already had.
    """
    if not cache.add(
        _escalation_mark(incident, called_at),
        value=True,
        timeout=ESCALATION_MARK_TIMEOUT,
    ):
        return False
    oncall_notified = _notify_oncall(incident, called_at, waiting_for)
    try:
        incident.conversation.send_message_and_save(
            SlackMessageIncidentCommanderCallEscalation(
                incident, waiting_for, oncall_notified=oncall_notified
            )
        )
    except SlackApiError:
        # Unlike a call or a reminder, it is not attempted again: the channel will never say
        # that the incident was escalated. Its mark keeps this error to one per call.
        logger.exception(
            f"Escalated incident #{incident.id} without a Commander, but could not say so in its channel (on-call notified: {oncall_notified})"
        )
    logger.info(
        f"Escalated incident #{incident.id}, without a Commander for {waiting_for} (on-call notified: {oncall_notified})"
    )
    return True


def _attempt_mark(incident: Incident) -> str:
    """Cache key holding when a call or a reminder was last attempted on this incident."""
    return f"commander_call_attempt:{incident.id}"


def _post_once_per_interval(
    incident: Incident,
    message: SlackMessageIncidentCommanderCall
    | SlackMessageIncidentCommanderCallReminder,
    now: datetime,
    interval: timedelta,
) -> bool:
    """Post the message unless one was attempted less than `interval` ago. Returns whether it was.

    The attempt is recorded before the message is posted: one that fails is not saved, and
    would otherwise be posted again by every run, each failure logged.
    """
    attempted_at: datetime | None = cache.get(_attempt_mark(incident))
    if attempted_at is not None and now - attempted_at < interval:
        return False
    cache.set(_attempt_mark(incident), now, timeout=int(interval.total_seconds()))
    incident.conversation.send_message_and_save(message)
    return True


def _make_the_missing_call(incident: Incident, now: datetime, missing: str) -> bool:
    """Make a call that should have been posted, once per interval. Returns whether it was.

    An incident that is never escalated is only called for during office hours, as for its
    reminders: only the call of the channel opening is made at any hour.
    """
    if _is_never_escalated(incident) and not is_during_office_hours(
        timezone.localtime(now)
    ):
        return False
    retry_interval = (
        timedelta(minutes=settings.FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES)
        or MISSING_CALL_RETRY_INTERVAL
    )
    if not _post_once_per_interval(
        incident, SlackMessageIncidentCommanderCall(incident), now, retry_interval
    ):
        return False
    logger.info(
        f"Called for a Commander on incident #{incident.id}: the call of {missing} was missing"
    )
    return True


def _missing_call_lookback(incident: Incident) -> timedelta:
    """How long a missing call is still made."""
    if _is_never_escalated(incident):
        return UNESCALATED_MISSING_CALL_LOOKBACK
    return _lookback()


def _call_due_mark(incident: Incident) -> str:
    """Cache key holding when a call due on this incident could not be posted."""
    return f"commander_call_due:{incident.id}"


def record_call_due(incident: Incident) -> None:
    """Record that a call for a Commander could not be posted: this task will make it."""
    cache.set(
        _call_due_mark(incident),
        timezone.now(),
        timeout=int(_missing_call_lookback(incident).total_seconds()),
    )


def clear_call_due(incident: Incident) -> None:
    """Forget a call recorded as due: a newer one was posted."""
    cache.delete(_call_due_mark(incident))


def _call_again(incident: Incident, now: datetime) -> None:
    """Send what is due for one incident that still has no Commander."""
    calls = _messages(incident, SlackMessageIncidentCommanderCall.id)
    due_since: datetime | None = cache.get(_call_due_mark(incident))
    if due_since is not None:
        if calls and calls[-1].ts >= due_since:
            # A call was posted since
            clear_call_due(incident)
        else:
            # Neither reminded nor escalated from the previous call: the delays will run
            # from this one
            if _make_the_missing_call(incident, now, "its priority change"):
                clear_call_due(incident)
            return
    if not calls:
        # The call of the channel opening could not be posted or saved: make it now, unless
        # the channel is still opening, or too old for this incident to be one this task follows
        channel_age = now - incident.conversation.created_at
        if FIRST_CALL_GRACE_PERIOD <= channel_age <= _missing_call_lookback(incident):
            _make_the_missing_call(incident, now, "the channel opening")
        return
    # The latest call: an incident raised again to P1-P3 starts over from its new call
    called_at = calls[-1].ts
    waiting_for = now - called_at
    never_escalated = _is_never_escalated(incident)
    if waiting_for > _lookback() and not never_escalated:
        return
    since_the_call = [
        message
        for message in _messages(
            incident,
            SlackMessageIncidentCommanderCallReminder.id,
            SlackMessageIncidentCommanderCallEscalation.id,
        )
        if message.ts >= called_at
    ]

    escalation_delay = _escalation_delay(incident)
    # An escalation whose message could not be posted is only known by its mark: the
    # incident is escalated all the same, and its reminders go on
    escalated = (
        any(
            message.ff_type == SlackMessageIncidentCommanderCallEscalation.id
            for message in since_the_call
        )
        or cache.get(_escalation_mark(incident, called_at)) is not None
    )
    if (
        escalation_delay
        and waiting_for >= escalation_delay
        and not escalated
        and _escalate(incident, called_at, waiting_for)
    ):
        return

    if never_escalated:
        # No escalation will ever end these calls: they go on until someone takes the role
        reminder_interval = timedelta(
            minutes=settings.FF_COMMANDER_CALL_UNESCALATED_REMINDER_INTERVAL_MINUTES
        )
        # An incident that can wait is not called for at night or over the weekend
        if not reminder_interval or not is_during_office_hours(timezone.localtime(now)):
            return
    else:
        reminder_interval = timedelta(
            minutes=settings.FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES
        )
        reminder_duration = timedelta(
            minutes=settings.FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES
        )
        if not reminder_interval or waiting_for >= reminder_duration:
            return
    last_message_at = max([called_at, *(message.ts for message in since_the_call)])
    if now - last_message_at >= reminder_interval and _post_once_per_interval(
        incident,
        SlackMessageIncidentCommanderCallReminder(incident, waiting_for),
        now,
        reminder_interval,
    ):
        logger.info(
            f"Called again for a Commander on incident #{incident.id}, without one for {waiting_for}"
        )


@shared_task(name="slack.call_for_commander")
def call_for_commander() -> None:
    """Repeat or escalate the call for a Commander, on every open incident that has none."""
    if not settings.ENABLE_SLACK:
        return
    now = timezone.now()
    since = now - _lookback()
    # Counted from the call, not from the declaration: the channel of an incident, and the
    # call with it, can come long after, when a P4 or a P5 is escalated to P1-P3.
    recently_called = Message.objects.filter(
        ff_type=SlackMessageIncidentCommanderCall.id, ts__gte=since
    ).values("incident_id")
    # An incident that is never escalated is followed for as long as it has no Commander
    ever_called = Message.objects.filter(
        ff_type=SlackMessageIncidentCommanderCall.id
    ).values("incident_id")
    incidents = (
        Incident.objects.filter(
            Q(id__in=recently_called)
            | Q(conversation__created_at__gte=since)
            # Its missing call waits for the office to open
            | Q(
                conversation__created_at__gte=now - UNESCALATED_MISSING_CALL_LOOKBACK,
                priority__value__gt=settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY,
            )
            # A call due after a priority change could not be posted (`record_call_due`)
            | Q(updated_at__gte=now - UNESCALATED_MISSING_CALL_LOOKBACK)
            | Q(
                id__in=ever_called,
                priority__value__gt=settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY,
            ),
            _status__lt=IncidentStatus.MITIGATED,
            conversation__isnull=False,
            # An incident lowered to P4 or P5 while nobody had taken the role is let go
            priority__value__lte=LOWEST_PRIORITY_WITH_A_COMMANDER,
        )
        # Nothing can be posted in an archived channel
        .exclude(conversation___status=ConversationStatus.ARCHIVED)
        .select_related("priority", "incident_category", "conversation")
        .prefetch_related("roles_set__role_type", "roles_set__user__slack_user")
    )
    for incident in incidents:
        if incident.commander is not None:
            continue
        # Runs can overlap, when a worker restarts with runs waiting: one at a time per incident
        lock = f"commander_call:{incident.id}"
        token = uuid.uuid4().hex
        if not cache.add(lock, value=token, timeout=INCIDENT_LOCK_TIMEOUT):
            continue
        try:
            _call_again(incident, now)
        except SlackApiError as e:
            # Slack refusing a call or a reminder, as in an archived channel, is no fault of
            # FireFighter, and the post is attempted again at the next interval
            logger.warning(
                f"Could not call for a Commander on incident #{incident.id}: Slack answered {e.response.get('error')}",
                exc_info=True,
            )
        except Exception:
            logger.exception(
                f"Could not call for a Commander on incident #{incident.id}"
            )
        finally:
            # A run that outlived its lock leaves alone the one of the run that took it since.
            # Not atomic: the lock can still expire and be taken between the two calls.
            if cache.get(lock) == token:
                cache.delete(lock)

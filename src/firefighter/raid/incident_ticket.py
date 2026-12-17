"""Creation of the Jira ticket of an incident.

One step of the declaration of an incident, shared by every way to declare one.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from django.core.cache import cache
from jira.exceptions import JIRAError
from requests.exceptions import ConnectionError as RequestsConnectionError
from urllib3.exceptions import ConnectTimeoutError

if TYPE_CHECKING:
    from firefighter.incidents.models.impact import ImpactLevel
    from firefighter.incidents.models.incident import Incident
    from firefighter.incidents.models.user import User
    from firefighter.jira_app.models import JiraUser
    from firefighter.raid.types import JiraObject

logger = logging.getLogger(__name__)

INCIDENT_LABEL_PREFIX: Final = "firefighter-incident-"
"""Label of the Jira issue of an incident declared through the API, followed by its id."""
CREATION_MARK_TIMEOUT: Final = 24 * 60 * 60
"""Seconds during which an attempt to create the issue of an incident is remembered."""
UNKNOWN_OUTCOME_WAIT: Final = 150
"""Seconds during which an attempt that may have created the issue blocks another one.

Assumed long enough for Jira's search to show an issue created by that attempt: past it, an
issue the search does not find was not created. Shorter than the three minutes after which
the follow-up task of an API incident makes its last run, so that this run can create it.
"""
CLOCK_SKEW: Final = timedelta(minutes=5)


class JiraIssueMayExistError(Exception):
    """An earlier attempt may have created the Jira issue, which Jira's search does not show yet."""


def incident_issue_label(incident: Incident) -> str:
    """The label of the Jira issue of an incident whose Jira step is retried."""
    return f"{INCIDENT_LABEL_PREFIX}{incident.id}"


def creation_mark_key(incident: Incident) -> str:
    """The cache key that records the attempts to create the Jira issue of an incident."""
    # With the creation time: a database restored or reset reuses the ids
    return f"raid_jira_issue_creation:{incident.id}:{int(incident.created_at.timestamp())}"


def create_jira_ticket_for_incident(
    incident: Incident,
    creator: User,
    impacts_data: dict[str, ImpactLevel],
    jira_extra_fields: dict[str, Any],
    *,
    retried: bool = False,
) -> None:
    """Create the Jira ticket of an incident, for every priority, and link the two.

    Beyond creating the ticket, it saves the impacts on it, sets its watchers, links it to
    the incident page and, when the incident has a Slack channel, to that channel. For P1-P3
    it bookmarks the ticket in the channel and refreshes the pinned announcement, which is
    how the announcement gets its Jira link. For P4-P5 it alerts the reporter and the
    channel of Jira alerts.

    Args:
        incident: The created Incident object
        creator: User creating the incident, used as the reporter of the ticket
        impacts_data: Dictionary of impact data
        jira_extra_fields: Fields that are sent to Jira and not stored on the incident
            (environments, platforms, customer and seller references)
        retried: The step runs again when it fails, as for an incident declared through
            the API. The issue then carries a label with the id of the incident, and an issue
            created by an earlier attempt that failed afterwards is linked instead of creating
            another one.

    Raises:
        JiraIssueMayExistError: An earlier attempt may have created the issue, which Jira
            does not show yet (only when `retried`).
    """
    # Imported here and not at module level: the callers patch these names at their source.
    from firefighter.incidents.forms.select_impact import SelectImpactForm
    from firefighter.raid.client import client as jira_client
    from firefighter.raid.forms import (
        alert_slack_new_jira_ticket,
        prepare_jira_fields,
        set_jira_ticket_watchers_raid,
    )
    from firefighter.raid.models import JiraTicket
    from firefighter.raid.service import (
        get_jira_user_from_user,
    )
    from firefighter.slack.messages.slack_messages import (
        SlackMessageIncidentDeclaredAnnouncement,
    )

    logger.info(f"Creating Jira ticket for incident {incident.id}")

    # Get Jira user
    jira_user: JiraUser = get_jira_user_from_user(creator)

    # Extract environments and platforms from jira_extra_fields
    environments = jira_extra_fields.get("environments", [])
    platforms = jira_extra_fields.get("platforms", [])

    # Build description (enhanced for P1-P3 with Slack channel, simple for P4-P5)
    if hasattr(incident, "conversation"):
        # P1-P3: Enhanced description with emoji and formatting
        description = f"""{incident.description}

🧯 This incident has been created for a critical incident.
📦 Incident category: {incident.incident_category.name}
{incident.priority.emoji} Priority: {incident.priority.name}
"""
    else:
        # P4-P5: Simple description
        description = incident.description

    # Prepare all Jira fields using common function (UNIFIED for all priorities)
    jira_fields = prepare_jira_fields(
        title=incident.title,
        description=description,
        priority=incident.priority.value,
        reporter=jira_user.id,
        incident_category=incident.incident_category.name,
        environments=environments,  # All environments for all priorities
        platforms=platforms,
        impacts_data=impacts_data,
        optional_fields={
            "zendesk_ticket_id": jira_extra_fields.get("zendesk_ticket_id", ""),
            "seller_contract_id": jira_extra_fields.get("seller_contract_id", ""),
            "zoho_desk_ticket_id": jira_extra_fields.get("zoho_desk_ticket_id", ""),
            "is_key_account": jira_extra_fields.get("is_key_account"),
            "is_seller_in_golden_list": jira_extra_fields.get("is_seller_in_golden_list"),
            "suggested_team_routing": jira_extra_fields.get("suggested_team_routing"),
        },
    )

    # Create Jira issue via API (UNIFIED)
    if retried:
        issue_data = _create_issue_once(incident, jira_fields)
    else:
        issue_data = jira_client.create_issue(**jira_fields)
    logger.info(f"Jira issue created: {issue_data.get('key')}")

    # Create JiraTicket in DB, linked to Incident (UNIFIED)
    jira_ticket = JiraTicket.objects.create(**issue_data, incident=incident)
    if retried:
        cache.delete(creation_mark_key(incident))

    # Save impact levels
    impacts_form = SelectImpactForm(impacts_data)
    impacts_form.save(incident=jira_ticket)

    # Set up Jira watchers
    set_jira_ticket_watchers_raid(jira_ticket)

    # Add Jira links to incident and Slack channel (if exists)
    jira_client.jira.add_simple_link(
        issue=str(jira_ticket.id),
        object={
            "url": incident.status_page_url,
            "title": f"FireFighter incident #{incident.id}",
        },
    )

    # Send Slack notifications based on priority
    # P1-P3 incidents have Slack channels, P4-P5 incidents don't
    if incident.priority.value <= 3:
        # P1-P3: Add Jira link to Slack channel (if exists)
        if hasattr(incident, "conversation"):
            logger.info(f"Adding Jira link to Slack channel for incident {incident.id}")
            jira_client.jira.add_simple_link(
                issue=str(jira_ticket.id),
                object={
                    "url": incident.conversation.link,
                    "title": f"Slack conversation #{incident.conversation.name}",
                },
            )

            # Add Jira bookmark to channel
            incident.conversation.add_bookmark(
                title="Jira ticket",
                link=jira_ticket.url,
                emoji=":jira_new:",
            )

            # Send incident announcement in channel
            incident.conversation.send_message_and_save(
                SlackMessageIncidentDeclaredAnnouncement(incident)
            )
    else:
        # P4-P5: Send DM and raid_alert notifications
        logger.info(f"Sending Slack alerts for P4-P5 incident {incident.id}")
        alert_slack_new_jira_ticket(jira_ticket)

    logger.info(f"Jira ticket creation complete for incident {incident.id}")


def _create_issue_once(incident: Incident, jira_fields: dict[str, Any]) -> JiraObject:
    """Create the issue of the incident, unless an earlier attempt did.

    An attempt can fail after Jira created the issue (reading it back, saving the
    `JiraTicket`): no `JiraTicket` exists, and the next attempt would create a second issue.
    So each attempt is recorded in the cache before the issue is created, with the key of
    the issue once Jira gives it, and the issue carries a label with the id of the incident:

    - an earlier attempt that got the key: its issue is linked;
    - an issue with the label, created since the incident and not linked yet: it is linked,
      which covers an attempt the cache forgot;
    - an earlier attempt that ended without knowing whether Jira created the issue (the
      connection broke during the request, or Jira answered with an error 5xx): no issue is
      created until Jira's search can be trusted to show it, `UNKNOWN_OUTCOME_WAIT` after
      that attempt.
    """
    from firefighter.raid.client import client as jira_client

    mark_key = creation_mark_key(incident)
    mark = cache.get(mark_key)
    if isinstance(mark, dict) and mark.get("key"):
        logger.warning(
            f"Linking Jira issue {mark['key']} to incident #{incident.id}: an earlier attempt created it, then failed"
        )
        return jira_client.get_issue(mark["key"])

    label = incident_issue_label(incident)
    earlier_issue = _unlinked_issue_with_label(incident, label)
    if earlier_issue is not None:
        logger.warning(
            f"Linking Jira issue {earlier_issue.get('key')} to incident #{incident.id}: an earlier attempt created it, then failed"
        )
        return earlier_issue

    if isinstance(mark, dict) and time.time() - mark.get("since", 0) < UNKNOWN_OUTCOME_WAIT:
        err_msg = (
            f"An earlier attempt to create the Jira issue of incident #{incident.id} may have created it, "
            f"and Jira's search does not show it yet. If the incident still has no Jira ticket, look for "
            f"the label {label} in Jira and link the issue by hand."
        )
        raise JiraIssueMayExistError(err_msg)

    cache.set(mark_key, {"since": time.time()}, CREATION_MARK_TIMEOUT)
    created_key: str | None = None

    def remember_key(key: str) -> None:
        nonlocal created_key
        created_key = key
        cache.set(mark_key, {"key": key}, CREATION_MARK_TIMEOUT)

    try:
        return jira_client.create_issue(
            **jira_fields, labels=[label], on_created=remember_key
        )
    except Exception as err:
        if created_key is None:
            if _issue_not_created(err):
                cache.delete(mark_key)
            else:
                # From now on: the wait runs from the end of the attempt
                cache.set(mark_key, {"since": time.time()}, CREATION_MARK_TIMEOUT)
        raise


def _unlinked_issue_with_label(incident: Incident, label: str) -> JiraObject | None:
    """The oldest issue with the label, created since the incident and linked to no ticket.

    The creation date sets aside an issue of another deployment of FireFighter that shares
    the Jira site, whose incident with the same id is older.
    """
    from firefighter.raid.client import client as jira_client
    from firefighter.raid.models import JiraTicket

    issues = jira_client.find_issues_with_label(label)
    linked = set(
        JiraTicket.objects.filter(
            id__in=[issue.get("id") for _, issue in issues]
        ).values_list("id", flat=True)
    )
    for created_at, issue in issues:
        if created_at >= incident.created_at - CLOCK_SKEW and issue.get("id") not in linked:
            return issue
    return None


def _issue_not_created(err: Exception) -> bool:
    """Whether a failed attempt surely created no issue.

    Jira refused the request (an error 4xx), or the connection to Jira could not be opened.
    A 5xx error may come from a proxy while Jira created the issue anyway.
    """
    if isinstance(err, JIRAError):
        return err.status_code is not None and 400 <= err.status_code < 500
    if isinstance(err, RequestsConnectionError):
        reason = getattr(err.args[0], "reason", None) if err.args else None
        # Refused, unknown host or timed out while connecting: nothing was sent (urllib3's
        # NewConnectionError and NameResolutionError are ConnectTimeoutErrors)
        return isinstance(reason, ConnectTimeoutError)
    return False

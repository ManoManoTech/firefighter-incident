"""Creation of the Jira ticket of an incident.

One step of the declaration of an incident, shared by every way to declare one.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from firefighter.incidents.models.impact import ImpactLevel
    from firefighter.incidents.models.incident import Incident
    from firefighter.incidents.models.user import User
    from firefighter.jira_app.models import JiraUser

logger = logging.getLogger(__name__)


def create_jira_ticket_for_incident(
    incident: Incident,
    creator: User,
    impacts_data: dict[str, ImpactLevel],
    jira_extra_fields: dict[str, Any],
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

    logger.info(f"UNIFIED FORM - Creating Jira ticket for incident {incident.id}")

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
    issue_data = jira_client.create_issue(**jira_fields)
    logger.info(f"UNIFIED FORM - Jira issue created: {issue_data.get('key')}")

    # Create JiraTicket in DB, linked to Incident (UNIFIED)
    jira_ticket = JiraTicket.objects.create(**issue_data, incident=incident)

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
            logger.info(f"UNIFIED FORM - Adding Jira link to Slack channel for incident {incident.id}")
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
        logger.info(f"UNIFIED FORM - Sending Slack alerts for P4-P5 incident {incident.id}")
        alert_slack_new_jira_ticket(jira_ticket)

    logger.info(f"UNIFIED FORM - Jira ticket creation complete for incident {incident.id}")

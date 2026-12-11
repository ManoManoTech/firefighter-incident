"""This module contains the logic to open an incident channel and invite responders.

XXX It might be divided into two signals/tasks, one for creating, one for inviting.
XXX Sending the end signal should be done by this signal's caller, not by this signal receiver directly.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.dispatch import receiver
from slack_sdk.errors import SlackApiError

from firefighter.incidents.signals import create_incident_conversation
from firefighter.slack.messages.slack_messages import (
    SlackMessageDeployWarning,
    SlackMessageIncidentCategoryGuidance,
    SlackMessageIncidentChannelMustBePrivate,
    SlackMessageIncidentDeclaredAnnouncement,
    SlackMessageIncidentDeclaredAnnouncementGeneral,
)
from firefighter.slack.models.conversation import Conversation
from firefighter.slack.models.incident_channel import IncidentChannel
from firefighter.slack.models.user import SlackUser
from firefighter.slack.rules import (
    should_post_category_guidance,
    should_publish_in_general_channel,
    should_publish_in_it_deploy_channel,
)
from firefighter.slack.signals import incident_channel_done

if TYPE_CHECKING:
    from firefighter.incidents.models.incident import Incident
    from firefighter.incidents.models.user import User

logger = logging.getLogger(__name__)


def _safely_send_announcement(
    conversation: Conversation | IncidentChannel,
    message: Any,
    *,
    context: str,
    incident_id: Any,
    **send_kwargs: Any,
) -> None:
    """Send an announcement message, swallowing SlackApiError so the calling flow keeps running."""
    try:
        conversation.send_message_and_save(message, **send_kwargs)
    except SlackApiError:
        logger.warning(
            "Could not post %s in conversation (channel_id=%s) for incident %s",
            context,
            getattr(conversation, "channel_id", "?"),
            incident_id,
            exc_info=True,
        )


@receiver(signal=create_incident_conversation)
def create_incident_slack_conversation(
    incident: Incident,
    *_args: Any,
    **_kwargs: Any,
) -> int | None:
    """Main process to open an incident channel, set it up and invite responders. It MUST be called when an incident is created.

    Args:
        incident (Incident): The incident to open. It should be saved before calling this function, and have its first incident update created.

    Kwargs:
        jira_extra_fields (dict): Optional dictionary of customer/seller fields for Jira ticket
        announce_globally (bool): Post the "declared" announcements in #tech-incidents and
            #it-deploy. False when the channel is opened for an escalated incident: the
            escalation itself is already broadcast as an incident update.

    """
    # Extract jira_extra_fields from kwargs
    jira_extra_fields = _kwargs.get("jira_extra_fields", {})
    announce_globally: bool = _kwargs.get("announce_globally", True)
    channel: IncidentChannel | None = IncidentChannel.objects.create_incident_channel(
        incident=incident
    )
    if not channel:
        logger.warning("Giving up on Slack channel creation for %s.", incident.id)
        return None

    new_channel_id: str = channel.channel_id
    if not new_channel_id:
        logger.warning("Missing channel id for %s.", incident.id)
        return None
    if not (
        incident.created_by
        and hasattr(incident.created_by, "slack_user")
        and incident.created_by.slack_user
    ):
        # A bot user, such as a service user declaring for a machine, is nobody in Slack
        if not hasattr(incident.created_by, "slack_user") and not (
            incident.created_by and incident.created_by.bot
        ):
            SlackUser.objects.add_slack_id_to_user(incident.created_by)
        logger.debug(incident.created_by)

    channel.conversations_join()

    channel.set_incident_channel_topic()

    # Add the person that opened the incident in the channel
    if (
        incident.created_by
        and hasattr(incident.created_by, "slack_user")
        and incident.created_by.slack_user
        and incident.created_by.slack_user.slack_id
    ):
        try:
            channel.invite_users([incident.created_by])
        except SlackApiError:
            logger.warning(
                f"Could not import Slack opener user! Slack ID: {incident.created_by.slack_user.slack_id}, User {incident.created_by}, Channel ID {new_channel_id}",
                exc_info=True,
            )
    elif not (incident.created_by and incident.created_by.bot):
        logger.warning("Could not find user Slack ID for opener_user!")

    # Send message in the created channel
    _safely_send_announcement(
        channel,
        SlackMessageIncidentDeclaredAnnouncement(incident),
        context="incident declared announcement",
        incident_id=incident.id,
        pin=True,
    )

    # Point the responders to the resources set on the incident category
    if should_post_category_guidance(incident):
        _safely_send_announcement(
            channel,
            SlackMessageIncidentCategoryGuidance(incident),
            context="incident category guidance",
            incident_id=incident.id,
            pin=True,
        )

    # The channel is public even for a private incident: ask for a Slack admin to convert it
    if incident.private:
        _safely_send_announcement(
            channel,
            SlackMessageIncidentChannelMustBePrivate(incident),
            context="channel must be private notice",
            incident_id=incident.id,
            pin=True,
        )

    # Post in general channel #tech-incidents if needed
    if announce_globally and should_publish_in_general_channel(
        incident, incident_update=None
    ):
        announcement_general = SlackMessageIncidentDeclaredAnnouncementGeneral(incident)

        tech_incidents_conversation = Conversation.objects.get_or_none(
            tag="tech_incidents"
        )
        if tech_incidents_conversation:
            _safely_send_announcement(
                tech_incidents_conversation,
                announcement_general,
                context="tech_incidents announcement",
                incident_id=incident.id,
            )
        else:
            logger.warning(
                "Could not find tech_incidents conversation! Is there a channel with tag tech_incidents?"
            )

    # Create a response team
    users_list: list[User] = incident.build_invite_list()

    # Invite all users
    incident.conversation.invite_users(users_list)

    # Post in #it-deploy if needed
    if announce_globally and should_publish_in_it_deploy_channel(incident):
        announcement_it_deploy = SlackMessageDeployWarning(incident)
        announcement_it_deploy.id = f"{announcement_it_deploy.id}_{incident.id}"

        it_deploy_conversation = Conversation.objects.get_or_none(tag="it_deploy")
        if it_deploy_conversation:
            _safely_send_announcement(
                it_deploy_conversation,
                announcement_it_deploy,
                context="it_deploy announcement",
                incident_id=incident.id,
            )
        else:
            logger.warning(
                "Could not find it_deploy conversation! Is there a channel with tag it_deploy?"
            )

    incident_channel_done.send_robust(
        sender=__name__,
        incident=incident,
        channel=channel,
        jira_extra_fields=jira_extra_fields,
    )
    return None

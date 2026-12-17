from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.dispatch.dispatcher import receiver
from slack_sdk.errors import SlackApiError

from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.models.incident_role_type import COMMANDER_ROLE_SLUG
from firefighter.incidents.signals import incident_key_events_updated, incident_updated
from firefighter.slack.messages.slack_messages import (
    SlackMessageDeployWarning,
    SlackMessageIncidentCategoryGuidance,
    SlackMessageIncidentCommanderCall,
    SlackMessageIncidentDowngradeHint,
    SlackMessageIncidentRolesUpdated,
    SlackMessageIncidentStatusUpdated,
)
from firefighter.slack.models.conversation import (
    Conversation,
    ConversationStatus,
    ConversationType,
    incident_has_writable_channel,
)
from firefighter.slack.rules import (
    should_post_category_guidance,
    should_publish_in_general_channel,
    should_publish_in_it_deploy_channel,
)
from firefighter.slack.tasks.call_for_commander import (
    LOWEST_PRIORITY_WITH_A_COMMANDER,
    clear_call_due,
    record_call_due,
)
from firefighter.slack.tasks.open_escalated_incident_channel import (
    open_escalated_incident_channel,
    opens_escalation_channel,
)

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import ManyRelatedManager

    from firefighter.incidents.models.incident import Incident
    from firefighter.incidents.models.incident_update import IncidentUpdate
    from firefighter.incidents.models.priority import Priority
    from firefighter.incidents.models.user import User
    from firefighter.slack.models.user import SlackUser
logger = logging.getLogger(__name__)

# Slack errors meaning the channel can no longer be written to: `chat.postMessage`
# answers `is_archived`, `chat.update` answers `is_inactive` (frozen, archived or
# deleted channel).
_CHANNEL_NOT_WRITABLE_ERRORS = frozenset({"is_archived", "is_inactive"})
# pylint: disable=unused-argument


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_channel_maintenance_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    """Keep the incident channel name and topic in sync.

    Registered on its own so a Slack failure here is contained by
    Signal.send_robust() instead of suppressing the publications below.
    """
    # Skip incidents without a channel (e.g., P4-P5) or whose channel is archived
    if not incident_has_writable_channel(incident):
        logger.debug(
            f"Skipping Slack channel update for incident {incident.id} (no writable channel)"
        )
        return

    incident.conversation.rename_if_needed()

    if (
        "priority_id" in updated_fields
        or "incident_category_id" in updated_fields
        or "_status" in updated_fields
    ):
        incident.conversation.set_incident_channel_topic()


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_update_status_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    """Publish the status update and the Key Events form in the incident channel."""
    publish_incident_channel_update(
        incident=incident,
        incident_update=incident_update,
        status_changed=bool("_status" in updated_fields),
    )


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_broadcast_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    """Broadcast the update to the org-wide channels.

    Kept out of the incident-channel handler on purpose: broadcast channels are
    independent, and losing one must never suppress what responders rely on.

    The escalation of an incident with no channel yet is announced by the task that opens
    its channel, so the announcement can name it.
    """
    old_priority: Priority | None = kwargs.get("old_priority")
    if opens_escalation_channel(incident, updated_fields, old_priority):
        return
    publish_broadcasts(
        incident=incident,
        incident_update=incident_update,
        status_changed=bool("_status" in updated_fields),
        old_priority=old_priority,
    )


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_check_dowmgrade_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    # Skip incidents without a channel (e.g., P4-P5) or whose channel is archived
    if not incident_has_writable_channel(incident):
        return

    # Only show downgrade hint when downgrading from critical (P1/P2/P3) to normal (P4/P5)
    old_priority: Priority | None = kwargs.get("old_priority")

    # Check if priority was actually changed
    if not incident_update.priority or "priority_id" not in updated_fields:
        return

    # New priority must be P4 or P5 (normal incident)
    new_priority_is_normal = incident_update.priority.value >= 4

    # Old priority must have been P1, P2, or P3 (critical incident)
    old_priority_was_critical = old_priority is not None and old_priority.value <= 3

    # Only show hint if downgrading from critical to normal
    if not (new_priority_is_normal and old_priority_was_critical):
        return

    # The decision to leave the channel belongs to the Commander: mention them, or the author
    # of the downgrade when nobody holds command. Posted publicly so responders know it is
    # pending and who owns it.
    decider: SlackUser | None = None
    try:
        commander_role = (
            incident.roles_set.filter(role_type__slug=COMMANDER_ROLE_SLUG)
            .select_related("user__slack_user")
            .get()
        )
        decider = getattr(commander_role.user, "slack_user", None)
    except incident.roles_set.model.DoesNotExist:
        pass
    if decider is None and incident_update.created_by is not None:
        decider = getattr(incident_update.created_by, "slack_user", None)

    incident.conversation.send_message_and_save(
        SlackMessageIncidentDowngradeHint(
            incident=incident, incident_update=incident_update, decider=decider
        )
    )


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_open_channel_on_escalation_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    """Open the Slack channel of a P4/P5 incident escalated to P1-P3.

    Mirror of the downgrade hint. Covers both IMPACT updates and the Jira priority sync, which
    goes through the same signal with no author. Deferred to Celery: opening a channel takes
    several Slack calls, and this signal runs inside the Jira webhook request.
    """
    old_priority: Priority | None = kwargs.get("old_priority")
    if old_priority is None or not opens_escalation_channel(
        incident, updated_fields, old_priority
    ):
        return

    escalated_by_id = incident_update.created_by_id
    open_escalated_incident_channel.delay(
        incident.id,
        str(escalated_by_id) if escalated_by_id else None,
        str(incident_update.id),
        str(old_priority.id),
    )


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_category_guidance_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    """Post the incident category guidance when it starts to apply to an existing channel.

    That is when the incident moves to another category, or when it is escalated from P4/P5 to
    P1-P3 while it already has a channel. An escalated incident with no channel yet gets the
    guidance from the channel creation instead.
    """
    if not incident_has_writable_channel(incident):
        return

    old_priority: Priority | None = kwargs.get("old_priority")
    category_changed = "incident_category_id" in updated_fields
    escalated = (
        "priority_id" in updated_fields
        and old_priority is not None
        and old_priority.value > 3
    )
    if not (category_changed or escalated) or not should_post_category_guidance(
        incident
    ):
        return

    incident.conversation.send_message_and_save(
        SlackMessageIncidentCategoryGuidance(incident)
    )


@receiver(signal=incident_updated, sender="update_status")
def incident_updated_call_for_a_commander_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    """Ask for a Commander again when the priority of an incident that has none is raised over a line.

    - Back to P1-P3 from P4 or P5. The call is made when the channel opens. An incident
      lowered to P4 or P5 is let go, and its channel stays: raised again, it would otherwise
      never be called for again.
    - Into the priorities that are escalated (`FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY`),
      from one that is not, as a P3 raised to P1 or P2. Its escalation delay would otherwise
      run from the call made when it was a P3: from hours ago, too late for the task to follow
      it, or from minutes ago, escalating it at once.

    The `slack.call_for_commander` task counts from this new call. One update makes one call.
    When it cannot be posted, it is recorded as due, and the task makes it.
    """
    old_priority: Priority | None = kwargs.get("old_priority")
    if "priority_id" not in updated_fields or old_priority is None:
        return
    old_value, new_value = old_priority.value, incident.priority.value
    lines = (
        # P1-P3 need a Commander
        LOWEST_PRIORITY_WITH_A_COMMANDER,
        # The priorities up to this one are escalated. A P4 or a P5 needs no Commander
        min(
            settings.FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY,
            LOWEST_PRIORITY_WITH_A_COMMANDER,
        ),
    )
    if not any(old_value > line >= new_value for line in lines):
        return
    if (
        incident.commander is not None
        or incident.status >= IncidentStatus.MITIGATED
        or not incident_has_writable_channel(incident)
    ):
        return
    try:
        incident.conversation.send_message_and_save(
            SlackMessageIncidentCommanderCall(incident)
        )
    except SlackApiError as e:
        record_call_due(incident)
        logger.warning(
            f"Could not call for a Commander on incident #{incident.id}, raised to {incident.priority.name}: Slack answered {e.response.get('error')}. The call will be made again.",
            exc_info=True,
        )
        return
    except Exception:
        record_call_due(incident)
        logger.exception(
            f"Could not call for a Commander on incident #{incident.id}, raised to {incident.priority.name}. The call will be made again."
        )
        return
    clear_call_due(incident)


@receiver(signal=incident_updated, sender="update_roles")
def incident_updated_update_roles_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    # Skip incidents without a channel (e.g., P4-P5) or whose channel is archived
    if not incident_has_writable_channel(incident):
        return

    # Publish a message to the conversation
    update_roles_message = SlackMessageIncidentRolesUpdated(
        incident=incident,
        incident_update=incident_update,
        first_update=False,
        updated_fields=updated_fields,
    )
    incident.conversation.send_message_and_save(update_roles_message)

    # Check if updated_fields map to existing IncidentRoleTypes that have a IncidentRole for this incident
    # If so, invite the users
    users_with_roles = incident.roles_set.filter(
        role_type__slug__in=[
            updated_field.removesuffix("_id") for updated_field in updated_fields
        ]
    ).select_related("user", "user__slack_user")
    users_to_invite = [
        role.user for role in users_with_roles if role.user.slack_user is not None
    ]

    incident.conversation.invite_users(list(users_to_invite))


@receiver(signal=incident_updated)
# pylint: disable=unused-argument
def incident_updated_reinvite_handler(
    sender: Any,
    incident: Incident,
    incident_update: IncidentUpdate,
    updated_fields: list[str],
    **kwargs: Any,
) -> None:
    # Skip incidents without a channel (e.g., P4-P5) or whose channel is archived
    if not incident_has_writable_channel(incident):
        return

    if incident.conversation.type == ConversationType.PRIVATE_CHANNEL:
        return

    # Rebuild the invite list
    full_invite_list: set[User] = set(incident.build_invite_list())

    # Check if users from the invite list are not in the channel
    members_manager: ManyRelatedManager[User] = incident.conversation.members  # type: ignore [assignment]
    already_invited_users = members_manager.all()
    missing_users = full_invite_list.difference(already_invited_users)

    if len(missing_users) > 0:
        incident.conversation.invite_users(list(missing_users))
    else:
        logger.info(f"No users to re-invite for incident {incident.id}")


@receiver(signal=incident_key_events_updated)
def incident_key_events_updated_handler(
    sender: Any,
    incident: Incident,
    **kwargs: Any,
) -> None:
    logger.info("Received incident_key_events_updated signal")

    # Skip incidents without a channel (e.g., P4-P5) or whose channel is archived
    if not incident_has_writable_channel(incident):
        logger.debug(
            f"Skipping key events update for incident {incident.id} (no writable channel)"
        )
        return

    # Skip key events for incidents closed directly
    if incident.closure_reason:
        logger.info(f"Skipping key events update for incident {incident.id} (direct closure)")
        return

    from firefighter.slack.views.modals.key_event_message import (
        SlackMessageKeyEvents,
    )

    try:
        incident.conversation.send_message_and_save(SlackMessageKeyEvents(incident))
    except SlackApiError as error:
        if error.response.get("error") not in _CHANNEL_NOT_WRITABLE_ERRORS:
            raise
        # The channel stopped being writable after the check above: typically the
        # incident was closed (which archives its channel) while a deferred timeline
        # sync was pending. Record it so later updates skip the channel.
        incident.conversation.status = ConversationStatus.ARCHIVED
        incident.conversation.save(update_fields=["_status"])
        logger.info(
            f"Skipping key events update for incident {incident.id}: "
            f"channel no longer writable ({error.response.get('error')})"
        )


def publish_incident_channel_update(
    incident: Incident,
    incident_update: IncidentUpdate,
    *,
    status_changed: bool = False,
) -> None:
    """Publishes the status update and the Key Events form in the incident channel."""
    # Skip incidents without a channel (e.g., P4-P5) or whose channel is archived
    if not incident_has_writable_channel(incident):
        logger.debug(
            f"Skipping status update publication for incident {incident.id} (no writable channel)"
        )
        return

    message = SlackMessageIncidentStatusUpdated(
        incident=incident,
        incident_update=incident_update,
        in_channel=True,
    )
    incident.conversation.send_message_and_save(message)

    if (
        incident.ask_for_milestones
        and status_changed
        and incident.status >= IncidentStatus.MITIGATED
        and not incident.closure_reason  # Don't show key events for direct closures
    ):
        from firefighter.slack.views.modals.key_event_message import (
            SlackMessageKeyEvents,
        )

        incident.conversation.send_message_and_save(
            SlackMessageKeyEvents(incident=incident)
        )


def publish_broadcasts(
    incident: Incident,
    incident_update: IncidentUpdate,
    *,
    status_changed: bool = False,
    old_priority: Priority | None = None,
) -> None:
    """Publishes the update to the org-wide broadcast channels."""
    # Post to #tech-incidents
    if should_publish_in_general_channel(
        incident=incident, incident_update=incident_update, old_priority=old_priority
    ):
        publish_update_in_general_channel(
            incident=incident,
            incident_update=incident_update,
            status_changed=status_changed,
            old_priority=old_priority,
        )

    if should_publish_in_it_deploy_channel(incident=incident):
        announcement_it_deploy = SlackMessageDeployWarning(incident)
        announcement_it_deploy.id = f"{announcement_it_deploy.id}_{incident.id}"

        it_deploy_conversation = Conversation.objects.get_or_none(tag="it_deploy")
        if it_deploy_conversation:
            it_deploy_conversation.send_message_and_save(announcement_it_deploy)
        else:
            logger.warning(
                "Could not find it_deploy conversation! Is there a channel with tag it_deploy?"
            )


def publish_update_in_general_channel(
    incident: Incident,
    incident_update: IncidentUpdate,
    *,
    status_changed: bool = False,
    old_priority: Priority | None = None,
) -> None:
    update_status_message_global = SlackMessageIncidentStatusUpdated(
        incident_update=incident_update,
        incident=incident,
        in_channel=False,
        status_changed=status_changed,
        old_priority=old_priority,
    )
    tech_incidents_conversation = Conversation.objects.get_or_none(tag="tech_incidents")
    if tech_incidents_conversation:
        tech_incidents_conversation.send_message_and_save(update_status_message_global)
    else:
        logger.warning(
            "Could not find tech_incidents conversation! Is there a channel with tag tech_incidents?"
        )

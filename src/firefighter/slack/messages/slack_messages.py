from __future__ import annotations

from textwrap import shorten
from typing import TYPE_CHECKING, Any, Never
from urllib.parse import urljoin

from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from slack_sdk.models.blocks.basic_components import (
    MarkdownTextObject,
    PlainTextObject,
    TextObject,
)
from slack_sdk.models.blocks.block_elements import ButtonElement, ImageElement
from slack_sdk.models.blocks.blocks import (
    ActionsBlock,
    Block,
    ContextBlock,
    DividerBlock,
    HeaderBlock,
    SectionBlock,
)
from slack_sdk.models.metadata import Metadata

from firefighter.firefighter.filters import readable_time_delta
from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.models.impact import LevelChoices
from firefighter.incidents.models.incident_membership import IncidentRole
from firefighter.incidents.models.incident_role_type import IncidentRoleType
from firefighter.slack.messages.base import (
    SectionBlockUpdateIntent,
    SlackMessageStrategy,
    SlackMessageSurface,
)
from firefighter.slack.models.conversation import Conversation
from firefighter.slack.models.message import Message
from firefighter.slack.slack_templating import (
    COMMANDER_ACTION_CLOSURE,
    COMMANDER_ACTION_POSTMORTEM,
    commander_action_opening,
    commander_ownership_block,
    date_time,
    slack_block_quote,
    slack_block_role_reassignment_hint,
    user_slack_handle_or_name,
)
from firefighter.slack.views.modals.close import CloseModal
from firefighter.slack.views.modals.downgrade_workflow import DowngradeWorkflowModal
from firefighter.slack.views.modals.trigger_oncall import OnCallModal
from firefighter.slack.views.modals.update import UpdateModal
from firefighter.slack.views.modals.update_roles import UpdateRolesModal
from firefighter.slack.views.modals.update_status import UpdateStatusModal

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import timedelta

    from firefighter.incidents.models.incident import Incident
    from firefighter.incidents.models.incident_update import IncidentUpdate
    from firefighter.incidents.models.priority import Priority
    from firefighter.slack.models.user import SlackUser

POSTMORTEM_HELP_URL: str | None = settings.SLACK_POSTMORTEM_HELP_URL
EMERGENCY_COMMUNICATION_GUIDE_URL: str | None = (
    settings.SLACK_EMERGENCY_COMMUNICATION_GUIDE_URL
)
SLACK_EMERGENCY_USERGROUP_ID: str | None = settings.SLACK_EMERGENCY_USERGROUP_ID
APP_DISPLAY_NAME: str = settings.APP_DISPLAY_NAME
SLACK_APP_EMOJI: str = settings.SLACK_APP_EMOJI


def get_key_events_accessory(incident: Incident) -> dict[str, Any]:
    from firefighter.slack.views.modals.key_event_message import SlackMessageKeyEvents

    key_events_msg = Message.objects.get_or_none(
        ff_type=SlackMessageKeyEvents.id, conversation=incident.conversation
    )
    if key_events_msg:
        return {
            "accessory": ButtonElement(
                text="Update key events",
                url=str(key_events_msg.get_permalink),
                value=str(key_events_msg.get_permalink),
                action_id="open_link",
            ),
        }

    return {}


class SlackMessageIncidentPostMortemReminder(SlackMessageSurface):
    id = "ff_incident_postmortem_reminder"

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"Incident #{self.incident.id} {self.incident.status.label}! Don't forget to make a post-mortem."

    def get_blocks(self) -> list[Block]:
        accessory_kwargs = get_key_events_accessory(self.incident)
        blocks: list[Block] = [
            HeaderBlock(text=f":star:  Incident {self.incident.status.label}  :star:"),
            DividerBlock(),
            SectionBlock(text=" :zap: *Don't forget to edit the post-mortem* :zap:"),
            SectionBlock(
                text="<!here> The post-mortem is *required* to close an incident P2 and below.\nPlease update the incident as you move in the post-mortem process, to keep track of incidents and avoid similar ones in the future. "
            ),
            commander_ownership_block(self.incident, COMMANDER_ACTION_POSTMORTEM),
            DividerBlock(),
            SectionBlock(text=":arrow_down:  *Post-mortem process*  :arrow_down: "),
            SectionBlock(
                text=f'1. When ready, update the incident status to "{IncidentStatus.POST_MORTEM.label}"',
                accessory=ButtonElement(
                    text="Update incident status",
                    value=str(self.incident.id),
                    action_id=UpdateStatusModal.open_action,
                ),
            ),
        ]

        # Add post-mortem editing options based on available services
        if confluence_pm := self.incident.confluence_postmortem:
            blocks.append(
                SectionBlock(
                    text="2. Edit your post-mortem on Confluence",
                    accessory=ButtonElement(
                        text="Edit post-mortem",
                        value=confluence_pm.page_edit_url,
                        url=confluence_pm.page_edit_url,
                        action_id="open_link",
                    ),
                )
            )
        elif (
            hasattr(self.incident, "jira_postmortem_for")
            and self.incident.jira_postmortem_for
        ):
            jira_pm = self.incident.jira_postmortem_for
            blocks.append(
                SectionBlock(
                    text="2. Edit your post-mortem on Jira",
                    accessory=ButtonElement(
                        text=f"Edit Jira post-mortem ({jira_pm.jira_issue_key})",
                        url=jira_pm.issue_url,
                        action_id="open_link",
                    ),
                )
            )

        # Continue with remaining steps
        blocks.extend(
            [
                SectionBlock(
                    text=f"3. Submit the key events to {APP_DISPLAY_NAME}",
                    **accessory_kwargs,
                ),
                SectionBlock(
                    text="4. Once everything has been submitted, close the incident",
                    accessory=ButtonElement(
                        text="Close incident",
                        value=str(self.incident.id),
                        action_id=CloseModal.open_action,
                    ),
                ),
                DividerBlock(),
                ContextBlock(
                    elements=[
                        MarkdownTextObject(
                            text=":bulb: Updating the status and creating a post-mortem is crucial for the Platform Operations Report presented during the Tech Weekly."
                        )
                    ]
                ),
            ]
        )

        if POSTMORTEM_HELP_URL:
            blocks.insert(
                5,
                SectionBlock(
                    text='Need guidance on how to create a post-mortem? See our presentation "PostMortems // How to run them after incidents?"',
                    accessory=ButtonElement(
                        text="Open presentation",
                        url=POSTMORTEM_HELP_URL,
                        value=POSTMORTEM_HELP_URL,
                        action_id="open_link",
                    ),
                ),
            )
        return blocks


class SlackMessageIncidentFixedNextActions(SlackMessageSurface):
    id = "ff_incident_fixed_next_actions"

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"Incident #{self.incident.id} {self.incident.status.label}!"

    def get_blocks(self) -> list[Block]:
        accessory_kwargs = get_key_events_accessory(self.incident)
        blocks: list[Block] = [
            HeaderBlock(text=f":star:  Incident {self.incident.status.label}  :star:"),
            DividerBlock(),
            commander_ownership_block(self.incident, COMMANDER_ACTION_CLOSURE),
            SectionBlock(text=":arrow_down:  *Next actions*  :arrow_down: "),
            SectionBlock(
                text=f"1. Submit the key events to {APP_DISPLAY_NAME}",
                **accessory_kwargs,
            ),
            SectionBlock(
                text="2. Once all key metrics have been submitted, close the incident",
                accessory=ButtonElement(
                    text="Close incident",
                    value=str(self.incident.id),
                    action_id=CloseModal.open_action,
                ),
            ),
            DividerBlock(),
        ]

        # Add post-mortem context message if any post-mortem service is enabled
        enable_confluence = getattr(settings, "ENABLE_CONFLUENCE", False)
        enable_jira_postmortem = getattr(settings, "ENABLE_JIRA_POSTMORTEM", False)

        if enable_confluence or enable_jira_postmortem:
            postmortem_text = "A post-mortem is *not* required for this incident.\nIf you want to create one, use `/incident postmortem` to create a new post-mortem page"

            if enable_confluence and enable_jira_postmortem:
                postmortem_text += " on Confluence or Jira."
            elif enable_confluence:
                postmortem_text += " on Confluence."
            elif enable_jira_postmortem:
                postmortem_text += " on Jira."

            blocks.append(
                ContextBlock(elements=[MarkdownTextObject(text=postmortem_text)])
            )

        return blocks


class SlackMessageIncidentDeclaredAnnouncement(SlackMessageSurface):
    id = "ff_incident_declared"
    incident: Incident
    strategy: SlackMessageStrategy = SlackMessageStrategy.UPDATE

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"A new {self.incident.priority} incident has been declared: {self.incident.title}"

    def get_blocks(self) -> list[Block]:
        # Build main fields (keep under 10 items due to Slack limit)
        fields = [
            f"{self.incident.priority.emoji} *Priority:* {self.incident.priority.name}",
            f":package: *Incident category:* {self.incident.incident_category.name}",
            f":speaking_head_in_silhouette: *Opened by:* {user_slack_handle_or_name(self.incident.created_by)}",
            f":calendar: *Created at:* {date_time(self.incident.created_at)}",
            f"{SLACK_APP_EMOJI} <{self.incident.status_page_url + '?utm_medium=FireFighter+Slack&utm_source=Slack+Message&utm_campaign=Announcement+Message+In+Channel'}|*{APP_DISPLAY_NAME} Status Page*>",
        ]
        if hasattr(self.incident, "jira_ticket") and self.incident.jira_ticket:
            fields.append(f":jira_new: <{self.incident.jira_ticket.url}|*Jira ticket*>")

        # Add custom fields if present (max to avoid exceeding 10 fields limit)
        if hasattr(self.incident, "custom_fields") and self.incident.custom_fields:
            custom_fields = self.incident.custom_fields
            if custom_fields.get("zendesk_ticket_id"):
                fields.append(
                    f":ticket: *Zendesk Ticket:* {custom_fields['zendesk_ticket_id']}"
                )
            if custom_fields.get("seller_contract_id"):
                fields.append(
                    f":memo: *Seller Contract:* {custom_fields['seller_contract_id']}"
                )
            if custom_fields.get("zoho_desk_ticket_id"):
                fields.append(
                    f":ticket: *Zoho Desk Ticket:* {custom_fields['zoho_desk_ticket_id']}"
                )
            if custom_fields.get("is_key_account") is True:
                fields.append(":star: *Key Account*")
            if custom_fields.get("is_seller_in_golden_list") is True:
                fields.append(":medal: *Golden List Seller*")

        blocks: list[Block] = [
            SectionBlock(
                text=f"{self.incident.priority.emoji} {self.incident.priority.name} - A new incident has been declared:"
            ),
            SectionBlock(text=f"*{shorten(self.incident.title, 2995)}*"),
            slack_block_quote(self.incident.description),
            DividerBlock(),
            SectionBlock(
                fields=fields[:10],  # Slack limits fields to 10 items max
                accessory=ButtonElement(
                    text="Update",
                    value=str(self.incident.id),
                    action_id=UpdateModal.open_action,
                ),
            ),
            *self._postmortem_blocks(),
            *self._impact_blocks(),
        ]
        return blocks

    def _postmortem_blocks(self) -> list[Block]:
        """Build post-mortem links block if any PM exists."""
        pm_fields = []

        if confluence_pm := self.incident.confluence_postmortem:
            pm_fields.append(
                f":confluence: <{confluence_pm.page_url}|*Confluence Post-mortem*>"
            )

        if (
            hasattr(self.incident, "jira_postmortem_for")
            and self.incident.jira_postmortem_for
        ):
            pm_fields.append(
                f":jira_new: <{self.incident.jira_postmortem_for.issue_url}|*Jira Post-mortem ({self.incident.jira_postmortem_for.jira_issue_key})*>"
            )

        if not pm_fields:
            return []

        return [
            DividerBlock(),
            SectionBlock(fields=pm_fields),
        ]

    def _impact_blocks(self) -> list[Block]:
        impacts = self.incident.impacts.all().order_by("impact_level__value")[:10]
        none_level = LevelChoices.NONE.value
        fields = [
            f"{impact.impact_type.emoji} *{impact.impact_type.name}*: {impact.impact_level.emoji if impact.impact_level.value != none_level else ''} {impact.impact_level.value_label}"
            for impact in impacts
        ]
        if len(fields) == 0:
            return [DividerBlock()]
        return [
            DividerBlock(),
            SectionBlock(fields=fields),
        ]


class SlackMessageIncidentChannelMustBePrivate(SlackMessageSurface):
    """Posted in the channel of a private incident, which the app can only create as public."""

    id = "ff_incident_channel_must_be_private"
    incident: Incident

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"Sensitive incident category ({self.incident.incident_category.name}): a Slack admin must convert this channel to private."

    def get_blocks(self) -> list[Block]:
        return [
            SectionBlock(
                text=MarkdownTextObject(
                    text=(
                        f":lock: *Sensitive incident category: {self.incident.incident_category.name}*\n"
                        "Only Slack admins can create private channels, so this channel was created as public. "
                        "*A Slack admin must convert it to private.* "
                        "Until then, do not share sensitive details here."
                    )
                )
            ),
        ]


class SlackMessageIncidentCategoryGuidance(SlackMessageSurface):
    """Useful information for the responders, set on the incident category in the back office."""

    id = "ff_incident_category_guidance"
    incident: Incident

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"Useful information for {self.incident.incident_category.name} incidents."

    def get_blocks(self) -> list[Block]:
        return [
            SectionBlock(
                text=MarkdownTextObject(
                    text=(
                        f":books: *Useful information for {self.incident.incident_category.name} incidents*\n"
                        f"{self.incident.incident_category.channel_guidance.strip()}"
                    )
                )
            ),
        ]


class SlackMessageIncidentDeclaredAnnouncementGeneral(SlackMessageSurface):
    id = "ff_general_incident_declared"
    incident: Incident

    def __init__(self, incident: Incident) -> None:
        """The message to post in general incident channel (tag=tech_incidents) when an incident is opened.

        Args:
            incident (Incident): Your incident
        """
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"A new {self.incident.priority} incident #{self.incident.id} has been declared: {self.incident.title}"

    def get_blocks(self) -> list[Block]:
        fields = [
            f"{self.incident.priority.emoji} *Priority:* {self.incident.priority.name}",
            f":package: *Incident category:* {self.incident.incident_category.name}",
            f"{SLACK_APP_EMOJI} <{self.incident.status_page_url + '?utm_medium=FireFighter+Slack&utm_source=Slack+Message&utm_campaign=Announcement+Message+General'}|*{APP_DISPLAY_NAME} Status Page*>",
            f":speaking_head_in_silhouette: *Opened by:* {user_slack_handle_or_name(self.incident.created_by)}",
            f":calendar: *Created at:* {date_time(self.incident.created_at)}",
        ]
        if hasattr(self.incident, "jira_ticket") and self.incident.jira_ticket:
            fields.append(f":jira_new: <{self.incident.jira_ticket.url}|*Jira ticket*>")
        blocks: list[Block] = [
            SectionBlock(
                text=f"{self.incident.priority.emoji} {self.incident.priority.name} - A new incident has been declared in #{self.incident.slack_channel_name}."
            ),
            SectionBlock(
                text=f"*{shorten(self.incident.title, 2995, placeholder='...')}*"
            ),
            slack_block_quote(self.incident.description),
            DividerBlock(),
            SectionBlock(fields=fields),
        ]

        return blocks


class SlackMessageIncidentCommanderCall(SlackMessageSurface):
    """Ask the responders of an incident that has no Commander to take the role.

    Posted when the channel of such an incident opens: an incident declared by a machine through
    the API, whose creator is a service user that holds no role. It mentions the user groups of
    the incident category, the responders that were invited, and lists what to check, since
    nobody chose the values the incident was declared with. The button opens the Update Roles
    modal, the existing way to take a role. Self-contained, so that it does not depend on the
    ordering of the other messages posted when the channel opens.
    """

    id = "ff_incident_commander_call"

    incident: Incident

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return (
            f"Incident #{self.incident.id} was declared automatically and has no "
            "Commander: please take the Commander role."
        )

    def _mentions(self) -> str:
        """Mentions of the user groups of the incident category, or an empty string."""
        return " ".join(
            f"<!subteam^{usergroup.usergroup_id}>"
            for usergroup in self.incident.incident_category.usergroups.all()
            if usergroup.usergroup_id
        )

    def _take_role_button(self) -> ButtonElement:
        return ButtonElement(
            text="Take the Commander role",
            value=str(self.incident.id),
            action_id=UpdateRolesModal.open_action,
        )

    def get_blocks(self) -> list[Block]:
        mentions = self._mentions()
        text = (
            ":rotating_light: This incident was declared automatically: nobody has looked "
            "at it yet, and it has no *Commander*."
        )
        text += (
            f" {mentions}, one of you please take the role."
            if mentions
            else " One of you please take the role."
        )
        return [
            SectionBlock(
                block_id="incident_commander_call",
                text=text,
                accessory=self._take_role_button(),
            ),
            ContextBlock(
                elements=[
                    MarkdownTextObject(
                        text=(
                            "Nobody chose what this incident was declared with. Please check "
                            "its *priority* and *category* (Update status), and its *title*, "
                            "*summary* and *environment* (Edit)."
                        )
                    )
                ]
            ),
        ]


class SlackMessageIncidentCommanderCallReminder(SlackMessageIncidentCommanderCall):
    """Repeat the call for a Commander, without mentioning the user groups again."""

    id = "ff_incident_commander_call_reminder"

    def __init__(self, incident: Incident, waiting_for: timedelta) -> None:
        self.waiting_for = waiting_for
        super().__init__(incident)

    def get_text(self) -> str:
        return (
            f"Incident #{self.incident.id} still has no Commander: "
            "please take the Commander role."
        )

    def get_blocks(self) -> list[Block]:
        return [
            SectionBlock(
                block_id="incident_commander_call_reminder",
                text=(
                    ":hourglass_flowing_sand: This incident has had no *Commander* for "
                    f"{readable_time_delta(self.waiting_for)}. One of you please take the role."
                ),
                accessory=self._take_role_button(),
            ),
        ]


class SlackMessageIncidentCommanderCallEscalation(SlackMessageIncidentCommanderCall):
    """Say that nobody took the Commander role in time, and whether the on-call was notified."""

    id = "ff_incident_commander_call_escalation"

    def __init__(
        self, incident: Incident, waiting_for: timedelta, *, oncall_notified: bool
    ) -> None:
        self.waiting_for = waiting_for
        self.oncall_notified = oncall_notified
        super().__init__(incident)

    def get_text(self) -> str:
        return (
            f"Incident #{self.incident.id} has had no Commander for "
            f"{readable_time_delta(self.waiting_for)}."
        )

    def get_blocks(self) -> list[Block]:
        mentions = self._mentions()
        text = (
            ":rotating_light: Nobody has taken the *Commander* role of this incident for "
            f"{readable_time_delta(self.waiting_for)}."
        )
        if self.oncall_notified:
            text += " The on-call has been notified."
        if mentions:
            text += f" {mentions}"
        return [
            SectionBlock(
                block_id="incident_commander_call_escalation",
                text=text,
                accessory=self._take_role_button(),
            ),
        ]


class SlackMessageIncidentRolesUpdated(SlackMessageSurface):
    """The message to post in the incident channel when the roles are updated.

    Args:
        incident (Incident): Your incident.
        incident_update (IncidentUpdate): The opening incident update.
        first_update (bool): Whether this is the first update of the incident. Defaults to False.
        updated_fields (list[str]): The fields that were updated. Defaults to None.
    """

    id = "ff_incident_roles_updated"

    incident: Incident
    incident_update: IncidentUpdate | None

    def __init__(
        self,
        incident: Incident,
        incident_update: IncidentUpdate | None,
        *,
        first_update: bool = False,
        updated_fields: list[str] | None = None,
    ) -> None:
        self.incident = incident
        self.incident_update = incident_update
        self.first_update = first_update
        self.updated_fields = updated_fields
        self._new_roles = self._get_updated_roles()
        super().__init__()

    def get_text(self) -> str:
        roles_text = [
            f"{role.role_type.name}: {user_slack_handle_or_name(role.user if hasattr(role, 'user') else None)}"
            for role in self._new_roles
        ]
        return f"Roles updated. {roles_text}. Updated by: {user_slack_handle_or_name(self.incident_update.created_by if self.incident_update else self.incident.created_by)}."

    def get_metadata(self) -> Metadata:
        return Metadata(
            event_type=self.id,
            event_payload={
                "ff_type": self.id,
                "incident_id": self.incident.id,
                "incident_update_id": (
                    str(self.incident_update.id) if self.incident_update else None
                ),
                "new_roles": {
                    role.role_type.slug: user_slack_handle_or_name(
                        role.user if hasattr(role, "user") else None
                    )
                    for role in self._new_roles
                },
            },
        )

    def get_blocks(self) -> list[Block]:
        blocks: list[Block] = []
        if not self.first_update:
            blocks.append(SectionBlock(text="_Roles updated._"))

        fields = [
            f"{role.role_type.emoji} *{role.role_type.name}:*\n{user_slack_handle_or_name(role.user if hasattr(role, 'user') else None)}"
            for role in self._new_roles
        ]
        if len(fields) == 0:
            fields.append("_No changes detected._")

        blocks.extend(
            [
                DividerBlock(),
                SectionBlock(
                    block_id="message_role_update",
                    fields=fields,
                    accessory=ButtonElement(
                        text="Update",
                        value=str(self.incident.id),
                        action_id=UpdateRolesModal.open_action,
                    ),
                ),
            ]
        )
        # State who owns driving the process from the very start, but only where that process
        # applies: P4/P5 incidents follow the Jira workflow, with no post-mortem to carry out.
        if self.first_update and self.incident.priority.value <= 3:
            blocks.extend(
                [
                    commander_ownership_block(self.incident, commander_action_opening()),
                    slack_block_role_reassignment_hint(),
                ]
            )
        if not self.first_update:
            blocks.append(
                ContextBlock(
                    elements=[
                        TextObject(
                            type="mrkdwn",
                            text=f":speaking_head_in_silhouette: *Updated by:* {user_slack_handle_or_name(self.incident_update.created_by if self.incident_update else self.incident.created_by)}",
                        )
                    ]
                )
            )

        return blocks

    def _get_updated_roles(self) -> Iterable[IncidentRole]:
        if self.updated_fields is None and not self.first_update:
            return []

        incident_roles: list[IncidentRole] = []

        role_types_queryset = IncidentRoleType.objects.all()
        if self.first_update:
            role_types_queryset = role_types_queryset.filter(required=True)
        if not self.first_update and self.updated_fields is not None:
            role_types_queryset = role_types_queryset.filter(
                slug__in=[
                    updated_field.removesuffix("_id")
                    for updated_field in self.updated_fields
                ]
            )
        # XXX Smelly
        for incident_role_type in role_types_queryset:
            # Get the IncidentRole if it exists in DB, or create it locally with User=None
            try:
                incident_role = IncidentRole.objects.select_related(
                    "user", "user__slack_user"
                ).get(incident=self.incident, role_type=incident_role_type)
            except IncidentRole.DoesNotExist:
                incident_role = IncidentRole(
                    incident=self.incident, role_type=incident_role_type, user=None
                )
            incident_roles.append(incident_role)
        return incident_roles


class SlackMessageIncidentStatusUpdated(SlackMessageSurface):
    id = "ff_incident_status_updated"
    incident: Incident
    incident_update: IncidentUpdate

    in_channel: bool = True
    title_text: str | None = None

    def __init__(
        self,
        incident: Incident,
        incident_update: IncidentUpdate,
        *args: Never,
        in_channel: bool = True,
        status_changed: bool = False,
        old_priority: Priority | None = None,
        **kwargs: Never,
    ) -> None:
        self.incident = incident
        self.incident_update = incident_update
        self.in_channel = in_channel
        # An incident without a channel (P4/P5, or a channel that could not be opened) is
        # named by its id, as on the Slack home tab
        name = incident.slack_channel_name or incident.id

        if self.in_channel:
            self.title_text = "A new incident update has been posted"
        elif incident.status == IncidentStatus.MITIGATED and status_changed:
            self.title_text = f":large_green_circle:  Incident #{name} has been {incident.status.label}.  :large_green_circle:"
        elif old_priority is not None and old_priority.value > 3:
            self.title_text = f"Incident #{name} has escalated from {old_priority.name} to {incident.priority.name}."
        else:
            self.title_text = f"Incident #{name} has received an update."
        super().__init__()

    def get_blocks(self) -> list[Block]:
        blocks: list[Block] = [SectionBlock(text=self.title_text)]

        if self.incident_update.message and self.incident_update.message != "":
            blocks.append(
                slack_block_quote(self.incident_update.message),
            )
        if self.incident_update.title and self.incident_update.title != "":
            blocks.append(
                SectionBlock(
                    text=f"New title: *{shorten(self.incident_update.title, 2985)}*"
                ),
            )
        if self.incident_update.description and self.incident_update.description != "":
            blocks.append(
                slack_block_quote(self.incident_update.description),
            )
        fields = []
        if self.in_channel:
            if self.incident_update.status:
                fields.append(
                    MarkdownTextObject(
                        text=f":information_source: *Status:* {self.incident.status.label}"
                    )
                )
            if self.incident_update.priority:
                fields.append(
                    MarkdownTextObject(
                        text=f":rotating_light: *Priority:* {self.incident.priority.emoji} {self.incident.priority.name}"
                    )
                )
            if self.incident_update.incident_category:
                fields.append(
                    MarkdownTextObject(
                        text=f":package: *Incident category:* {self.incident.incident_category.group.name} - {self.incident.incident_category.name}"
                    )
                )
            if self.incident_update.environment:
                fields.append(
                    MarkdownTextObject(
                        text=f":round_pushpin: *Environment:* {self.incident_update.environment.value}"
                    )
                )

        if len(fields) > 0:
            blocks.extend(
                [
                    DividerBlock(),
                    SectionBlock(
                        block_id="message_status_update",
                        fields=fields,
                        accessory=(
                            ButtonElement(
                                text="Update",
                                value=str(self.incident.id),
                                action_id=UpdateStatusModal.open_action,
                            )
                            if self.in_channel
                            and not self.incident.status.is_terminal
                            else None
                        ),
                    ),
                ]
            )

        if self.incident_update.created_by:
            blocks.append(
                ContextBlock(
                    elements=[
                        TextObject(
                            type="mrkdwn",
                            text=f":speaking_head_in_silhouette: *Posted by:* {user_slack_handle_or_name(self.incident_update.created_by)}",
                        )
                    ]
                )
            )

        # Add post mortem reminder if incident is back to MITIGATED and a post mortem already exists
        if (self.incident.status == IncidentStatus.MITIGATED
            and hasattr(self.incident, "jira_postmortem_for")
            and self.incident.jira_postmortem_for):
            jira_pm = self.incident.jira_postmortem_for
            blocks.extend([
                DividerBlock(),
                SectionBlock(
                    text=(
                        f":memo: *Reminder:* This incident already has an existing post mortem:\n"
                        f"• Jira: <{jira_pm.issue_url}|{jira_pm.jira_issue_key}>\n\n"
                        f"Please update it with any new findings from this reopening."
                    )
                ),
                SectionBlock(
                    text="Need guidance on how to fill Post-Mortems in Jira?",
                    accessory=ButtonElement(
                        text="Open documentation",
                        url="https://manomano.atlassian.net/wiki/spaces/TC/pages/5639635000/How+to+fill+Post-Mortems+in+Jira",
                        value="jira_postmortem_documentation",
                        action_id="open_link",
                    ),
                )
            ])

        return blocks

    def get_metadata(self) -> Metadata:
        return Metadata(
            event_type=self.id,
            event_payload={
                "incident_id": self.incident.id,
                "incident_update_id": str(self.incident_update.id),
            },
        )

    def get_text(self) -> str:
        return f"Incident #{self.incident.id} has received an update."

    def get_slack_message_options(
        self, *args: Never, **kwargs: Never
    ) -> dict[str, bool]:
        return {
            "unfurl_links": False,
        }


class SlackMessageIncidentPostMortemCreated(SlackMessageSurface):
    id = "ff_incident_postmortem_created"
    incident: Incident

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        """Generate text with links to all available post-mortems."""
        parts = ["📔 The post-mortem has been created:"]

        # Add Confluence link if available
        if confluence_pm := self.incident.confluence_postmortem:
            parts.append(f"• Confluence: {confluence_pm.page_url}")

        # Add Jira link if available
        if hasattr(self.incident, "jira_postmortem_for"):
            jira_pm = self.incident.jira_postmortem_for
            parts.append(f"• Jira: {jira_pm.issue_url} ({jira_pm.jira_issue_key})")

        return "\n".join(parts)

    def get_blocks(self) -> list[Block]:
        blocks: list[Block] = [SectionBlock(text=self.get_text())]

        # Add documentation link if Jira post-mortem exists
        if (
            hasattr(self.incident, "jira_postmortem_for")
            and self.incident.jira_postmortem_for
        ):
            blocks.append(
                SectionBlock(
                    text="Need guidance on how to fill Post-Mortems in Jira? See our documentation",
                    accessory=ButtonElement(
                        text="Open documentation",
                        url="https://manomano.atlassian.net/wiki/spaces/TC/pages/5639635000/How+to+fill+Post-Mortems+in+Jira",
                        value="jira_postmortem_documentation",
                        action_id="open_link",
                    ),
                )
            )

        if getattr(settings, "ENABLE_DUST", False):
            blocks.append(
                SectionBlock(
                    text="Generate and update the post-mortem with Dust AI",
                    accessory=ButtonElement(
                        text="Generate post-mortem with Dust",
                        value=str(self.incident.id),
                        action_id="generate_dust_postmortem",
                    ),
                )
            )

        return blocks


class SlackMessageIncidentPostMortemCreatedAnnouncement(SlackMessageSurface):
    """Message to announce post-mortem creation in #critical-incidents (tech_incidents tag)."""

    id = "ff_incident_postmortem_created_announcement"
    incident: Incident

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        """Generate announcement text for critical incidents channel."""
        return f"📔 Post-mortem created for {self.incident.priority} incident #{self.incident.id}: {self.incident.title}"

    def get_blocks(self) -> list[Block]:
        fields = [
            f"{self.incident.priority.emoji} *Priority:* {self.incident.priority.name}",
            f":calendar: *Created at:* {date_time(self.incident.created_at)}",
            f":slack: *Channel:* <#{self.incident.conversation.channel_id}>",
        ]

        # Add Confluence link if available
        if confluence_pm := self.incident.confluence_postmortem:
            fields.append(
                f":confluence: <{confluence_pm.page_url}|*Confluence Post-Mortem*>"
            )

        # Add Jira link if available
        if hasattr(self.incident, "jira_postmortem_for"):
            jira_pm = self.incident.jira_postmortem_for
            fields.append(
                f":jira_new: <{jira_pm.issue_url}|*Jira Post-Mortem ({jira_pm.jira_issue_key})*>"
            )

        blocks: list[Block] = [
            SectionBlock(
                text=f"📔 *Post-mortem created for incident #{self.incident.id}*"
            ),
            SectionBlock(
                text=f"*{shorten(self.incident.title, 2995, placeholder='...')}*"
            ),
            DividerBlock(),
            SectionBlock(fields=fields),
        ]

        return blocks


class SlackMessageIncidentProcessReminder(SlackMessageSurface):
    """Reminder that a mitigated incident still has to be driven through to closure.

    Sent to the incident channel once the incident has sat mitigated for
    `FF_PROCESS_REMINDER_FIRST_DELAY`, then again every `FF_PROCESS_REMINDER_REPEAT_DELAY`
    of inactivity. The ask depends on the incident: complete the post-mortem when the
    priority requires one (P1/P2), submit the key events and close otherwise (P3).

    The `id` keeps its historical value: it is stored on every reminder already sent
    (`Message.ff_type`) and is what the task reads to know when it last reminded.
    """

    id = "ff_incident_postmortem_reminder_5days"
    incident: Incident

    def __init__(self, incident: Incident, stale_for: timedelta | None = None) -> None:
        self.incident = incident
        self.stale_for = stale_for
        super().__init__()

    @property
    def _needs_postmortem(self) -> bool:
        return self.incident.needs_postmortem

    def get_text(self) -> str:
        if self._needs_postmortem:
            return f"⏰ Reminder: the post-mortem for incident #{self.incident.id} still has to be completed"
        return f"⏰ Reminder: incident #{self.incident.id} still has to be closed"

    def _situation_text(self) -> str:
        mitigated_for = (
            readable_time_delta(timezone.now() - self.incident.mitigated_at)
            if self.incident.mitigated_at
            else None
        )
        situation = (
            f"This incident has been mitigated for {mitigated_for}."
            if mitigated_for
            else "This incident has been mitigated."
        )
        if self.stale_for is not None:
            situation += (
                f" The process has not moved for {readable_time_delta(self.stale_for)}."
            )
        if self._needs_postmortem:
            return f"{situation} The post-mortem *must* be completed to close the incident."
        return f"{situation} The key events *must* be submitted before the incident can be closed."

    def get_blocks(self) -> list[Block]:
        blocks: list[Block] = [
            HeaderBlock(
                text=PlainTextObject(
                    text="⏰ Incident process reminder ⏰",
                    emoji=True,
                )
            ),
            SectionBlock(text=self._situation_text()),
            commander_ownership_block(
                self.incident,
                COMMANDER_ACTION_POSTMORTEM
                if self._needs_postmortem
                else COMMANDER_ACTION_CLOSURE,
            ),
            DividerBlock(),
        ]

        # Add links to post-mortems
        pm_links = []
        if confluence_pm := self.incident.confluence_postmortem:
            pm_links.append(
                ButtonElement(
                    text="Open Post-Mortem (Confluence)",
                    url=confluence_pm.page_edit_url,
                    action_id="open_link",
                )
            )

        if hasattr(self.incident, "jira_postmortem_for"):
            jira_pm = self.incident.jira_postmortem_for
            pm_links.append(
                ButtonElement(
                    text=f"Open Jira Post-Mortem ({jira_pm.jira_issue_key})",
                    url=jira_pm.issue_url,
                    action_id="open_link",
                )
            )

        if pm_links:
            blocks.append(ActionsBlock(elements=pm_links))

        next_step = (
            "Update the incident status or close it once the post-mortem is complete."
            if self._needs_postmortem
            else "Submit the key events, then close the incident."
        )
        blocks.extend(
            [
                DividerBlock(),
                SectionBlock(
                    text=next_step,
                    accessory=ButtonElement(
                        text="Update status",
                        value=str(self.incident.id),
                        action_id=UpdateStatusModal.open_action,
                    ),
                ),
                # A process that stopped moving is often a sign that command sits with someone
                # who has moved on, so offer the hand-over right here.
                SectionBlock(
                    text="Still the right owner?",
                    accessory=ButtonElement(
                        text="Update roles",
                        value=str(self.incident.id),
                        action_id=UpdateRolesModal.open_action,
                    ),
                ),
                slack_block_role_reassignment_hint(),
            ]
        )

        return blocks


class SlackMessageIncidentProcessReminderAnnouncement(SlackMessageSurface):
    """Announcement version of the process reminder, for the #critical-incidents channel.

    Only published on the first reminder: the repeats stay in the incident channel.
    """

    id = "ff_incident_postmortem_reminder_5days_announcement"
    incident: Incident

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return f"⏰ Post-mortem reminder for {self.incident.priority} incident #{self.incident.id}: {self.incident.title}"

    def get_blocks(self) -> list[Block]:
        commander = self.incident.commander
        fields = [
            f"{self.incident.priority.emoji} *Priority:* {self.incident.priority.name}",
            f":calendar: *Mitigated:* {date_time(self.incident.mitigated_at) if self.incident.mitigated_at else 'Unknown'}",
            f":slack: *Channel:* <#{self.incident.conversation.channel_id}>",
            f"🧑‍✈️ *Commander:* {user_slack_handle_or_name(commander.user) if commander else '∅'}",
        ]

        # Add post-mortem links
        if confluence_pm := self.incident.confluence_postmortem:
            fields.append(
                f":confluence: <{confluence_pm.page_url}|*Confluence Post-Mortem*>"
            )

        if hasattr(self.incident, "jira_postmortem_for"):
            jira_pm = self.incident.jira_postmortem_for
            fields.append(
                f":jira_new: <{jira_pm.issue_url}|*Jira Post-Mortem ({jira_pm.jira_issue_key})*>"
            )

        mitigated_for = (
            readable_time_delta(timezone.now() - self.incident.mitigated_at)
            if self.incident.mitigated_at
            else None
        )
        overdue = (
            f"_This incident has been mitigated for {mitigated_for}. Post-mortem completion is overdue._"
            if mitigated_for
            else "_Post-mortem completion is overdue._"
        )
        blocks: list[Block] = [
            SectionBlock(
                text=f"⏰ *Post-mortem reminder for incident #{self.incident.id}*"
            ),
            SectionBlock(
                text=f"*{shorten(self.incident.title, 2995, placeholder='...')}*\n{overdue}"
            ),
            DividerBlock(),
            SectionBlock(fields=fields),
        ]

        return blocks


class SlackMessageIncidentDuringOffHours(SlackMessageSurface):
    id = "ff_incident_during_off_hours"

    def get_text(self) -> str:
        return "We are out of office hours. If you need it, you can trigger an on-call response with `/incident oncall`."

    def get_blocks(self) -> list[Block]:
        oncall_url = urljoin(settings.BASE_URL, reverse("pagerduty:oncall-list"))
        return [
            SectionBlock(
                text=f":palm_tree: *Incident during out of office hours* :palm_tree: \nIf you need help, you can trigger an on-call that will call the person in charge in the gear.\n_You can also see current on-call people and their escalation on <{oncall_url}|this page>._",
                accessory=ImageElement(
                    image_url="https://freesvg.org/img/phone-call-icon.png",
                    alt_text="phone icon",
                ),
            ),
            ContextBlock(
                elements=[
                    TextObject(
                        type="mrkdwn",
                        text=":bulb: _You can also access the on-call menu with `/incident oncall`, on any incident_",
                    )
                ]
            ),
            ActionsBlock(
                elements=[
                    ButtonElement(
                        text=TextObject(
                            type="plain_text",
                            text=":phone: Select on-call gear",
                            emoji=True,
                        ),
                        action_id=OnCallModal.open_action,
                        style="primary",
                    ),
                    ButtonElement(
                        text=TextObject(
                            type="plain_text",
                            text=":confluence: See on-call & escalation",
                            emoji=True,
                        ),
                        action_id="open_link",
                        url=oncall_url,
                    ),
                ]
            ),
        ]


class SlackMessageIncidentUpdateReminder(SlackMessageSurface):
    id = "ff_incident_update_reminder"

    def __init__(self, incident: Incident, time_delta_fmt: str):
        self.incident = incident
        self.time_delta_fmt = time_delta_fmt
        super().__init__()

    def get_blocks(self) -> list[Block]:
        if self.incident.priority.value >= 4:
            text = f"It is a {self.incident.priority.name} incident with no update for {self.time_delta_fmt}. You may want to update this incident."
        else:
            text = f"It is a {self.incident.priority.name} incident and a lot of people, customers and employees, are probably impacted. This incident has no update for {self.time_delta_fmt}. You need to update this incident to broadcast information in #tech-incidents."

        return [
            HeaderBlock(
                text=PlainTextObject(
                    text=":robot_face: Reminder to update this incident :robot_face:",
                    emoji=True,
                )
            ),
            SectionBlock(text=MarkdownTextObject(text=text)),
            SectionBlockUpdateIntent(self.incident),
        ]

    def get_text(self) -> str:
        return "Reminder to update this incident :)"


class SlackMessageIncidentComProcess(SlackMessageSurface):
    id = "ff_incident_com_process"
    incident: Incident

    def __init__(self, incident: Incident):
        self.incident = incident
        super().__init__()

    def get_blocks(self) -> list[Block]:
        mention_emergency_process = (
            f"\n\n:arrow_right: <{EMERGENCY_COMMUNICATION_GUIDE_URL}|COM PROCESS> "
            if SLACK_EMERGENCY_USERGROUP_ID
            else ""
        )
        mention_usergroup = (
            f":arrow_left:\n\n :loudspeaker: <!subteam^{SLACK_EMERGENCY_USERGROUP_ID}> *must* be informed."
            if SLACK_EMERGENCY_USERGROUP_ID
            else ""
        )
        return [
            HeaderBlock(
                text=PlainTextObject(
                    text=":robot_face: Emergency communication :robot_face:", emoji=True
                )
            ),
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"As a {self.incident.priority.name} incident, it may drastically impact our customers for hours. If so, we created a emergency procedure to communicate with them.{mention_emergency_process}{mention_usergroup}"
                )
            ),
        ]

    def get_text(self) -> str:
        return f"Follow the communication process for {self.incident.priority.name} incidents."


class SlackMessageDeployWarning(SlackMessageSurface):
    id = "ff_deploy_warning"
    incident: Incident
    strategy: SlackMessageStrategy = SlackMessageStrategy.REPLACE

    def __init__(self, incident: Incident):
        self.incident = incident
        super().__init__()

    def get_blocks(self) -> list[Block]:
        blocks = [
            HeaderBlock(
                text=PlainTextObject(
                    text=f":warning: Deploy warning {'(Mitigated) ' if self.incident.status == IncidentStatus.MITIGATED else ''}:warning:",
                    emoji=True,
                )
            ),
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"\nWe currently have a {self.incident.priority} {APP_DISPLAY_NAME} incident in our platform (#{self.incident.conversation.name}), refrain to deploy until it's resolved\n"
                )
            ),
        ]

        if self.incident.status >= IncidentStatus.MITIGATED:
            blocks.extend(
                [
                    SectionBlock(
                        text=MarkdownTextObject(
                            text=f":white_check_mark: *UPDATE*: Incident #{self.incident.conversation.name} has been mitigated, you can resume your deployments."
                        )
                    )
                ]
            )
        return blocks

    def get_text(self) -> str:
        return f"Warning: We have a {self.incident.priority} {APP_DISPLAY_NAME} incident in our platform, refrain to deploy until it's resolved"


class SlackMessagesSOS(SlackMessageSurface):
    id = "ff_sos"

    def __init__(self, incident: Incident, usergroup: str):
        self.incident = incident
        self.usergroup_target = usergroup
        super().__init__()

    def get_blocks(self) -> list[Block]:
        return [
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"{SLACK_APP_EMOJI} *We need help on incident #{self.incident.conversation.name}* _incident:firefighter:"
                )
            ),
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"Hello {self.usergroup_target}\nIncident responders have asked for help on a critical incident. This incident is a *{self.incident.priority.name}* and concerns the *{self.incident.incident_category.group.name}/{self.incident.incident_category}* domain.\n\nPlease help the team working to mitigate it :lovecommunity:"
                )
            ),
        ]

    def get_text(self) -> str:
        return f"Hello {self.usergroup_target}, we need your help on {self.incident.priority.name} incident {self.incident.conversation.name}."


class SlackMessageRoleAssignedToYou(SlackMessageSurface):
    id = "ff_role_assigned_to_you"

    def __init__(
        self,
        incident: Incident,
        role_type: IncidentRoleType,
        *,
        first_update: bool = False,
    ):
        self.incident = incident
        self.role_type: IncidentRoleType = role_type
        self.first_update: bool = first_update
        super().__init__()

    def get_blocks(self) -> list[Block]:
        context_elements = [
            MarkdownTextObject(
                text=f":link: <{self.role_type.url}|More information and guidance about the {self.role_type.name.lower()} role>"
            ),
        ]
        if self.first_update and self.role_type.required:
            context_elements.append(
                MarkdownTextObject(
                    text=":bulb: _You have been assigned this role automatically because you created the incident. If you're not the right person for it, talk it over in the incident channel so a more suitable responder can take it over, with their agreement._"
                )
            )
        return [
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"{SLACK_APP_EMOJI} *Incident #{self.incident.conversation.name}*:"
                )
            ),
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"*{self.role_type.emoji} You have been assigned the {self.role_type.name} role*"
                )
            ),
            slack_block_quote(self.role_type.summary),
            ContextBlock(elements=context_elements),
        ]

    def get_text(self) -> str:
        return f"You have been assigned the {self.role_type.name} role on incident #{self.incident.conversation.name}."


class SlackMessageIncidentDowngradeHint(SlackMessageSurface):
    """Public message asking the Incident Commander whether to keep the channel of a downgraded incident."""

    id = "ff_incident_downgrade_hint"

    def __init__(
        self,
        incident: Incident,
        incident_update: IncidentUpdate,
        decider: SlackUser | None = None,
    ) -> None:
        self.incident = incident
        self.incident_update = incident_update
        self.decider = decider
        super().__init__()

    @property
    def _decider_mention(self) -> str:
        return f"<@{self.decider.slack_id}>" if self.decider else "Incident Commander"

    def get_blocks(self) -> list[Block]:
        return [
            SectionBlock(
                text=MarkdownTextObject(
                    text=f"{SLACK_APP_EMOJI} *Incident #{self.incident.conversation.name}* is now {self.incident.priority.name}, a non-critical priority."
                )
            ),
            SectionBlock(
                text=MarkdownTextObject(
                    text=(
                        f"{self._decider_mention}, as Incident Commander the decision is yours. "
                        "A non-critical incident usually follows its Jira ticket, without a Slack channel. "
                        "You may keep this channel if it helps coordinate the response, but this is not the usual process for a non-critical incident."
                    )
                )
            ),
            SectionBlock(
                text=MarkdownTextObject(
                    text="To switch to the Jira-ticket workflow, click the button. After confirmation, it will close this channel and keep the Jira ticket open."
                ),
                accessory=ButtonElement(
                    text="Change workflow",
                    action_id=DowngradeWorkflowModal.open_action,
                    value=str(self.incident.id),
                ),
            ),
            ContextBlock(
                elements=[
                    MarkdownTextObject(
                        text=f":bulb: You can also switch with `{settings.SLACK_INCIDENT_COMMAND} downgrade`"
                    )
                ]
            ),
        ]

    def get_text(self) -> str:
        return f"Incident #{self.incident.id} is now {self.incident.priority.name}: {self._decider_mention}, please decide whether to keep this channel or switch to the Jira-ticket workflow."


class SlackMessageIncidentDeclarationFailed(SlackMessageSurface):
    """Private message sent to the reporter when the incident declaration workflow fails."""

    id = "ff_incident_declaration_failed"

    def __init__(self) -> None:
        self.support_channel = Conversation.objects.get_or_none(tag="dev_firefighter")
        super().__init__()

    def get_text(self) -> str:
        where = (
            f"in <#{self.support_channel.channel_id}>"
            if self.support_channel
            else "to the incident management team"
        )
        return (
            f"{SLACK_APP_EMOJI} :warning: Something went wrong while declaring your incident: "
            "it may have been only partially created (for example without its Jira ticket). "
            f"Please leave a message {where} so we can check it."
        )


class SlackMessageIncidentChannelArchivedAlert(SlackMessageSurface):
    """Posted in the support channel when an incident channel is archived before closure."""

    id = "ff_incident_channel_archived_alert"

    def __init__(self, incident: Incident, archiver_slack_id: str) -> None:
        self.incident = incident
        self.archiver_slack_id = archiver_slack_id
        super().__init__()

    def get_text(self) -> str:
        return (
            f":file_cabinet: <@{self.archiver_slack_id}> archived the channel of incident "
            f"<{self.incident.status_page_url}|#{self.incident.id}> while it is still "
            f"{self.incident.status.label}. The incident is not closed in IMPACT and its "
            "reminders stop: unarchive the channel, then close the incident with `/incident close`."
        )


class SlackMessageIncidentOriginUpdated(SlackMessageSurface):
    """Posted in the incident channel when the Commander records where the incident comes from."""

    id = "ff_incident_origin_updated"

    def __init__(self, incident: Incident, origin: str, author_slack_id: str | None) -> None:
        self.incident = incident
        self.origin = origin
        self.author_slack_id = author_slack_id
        super().__init__()

    def get_text(self) -> str:
        author = f" by <@{self.author_slack_id}>" if self.author_slack_id else ""
        return f":handshake: Origin of the incident set to *{self.origin}*{author}."


class SlackMessagePartnerCreated(SlackMessageSurface):
    """Posted in the support channel when a user adds a partner, so the list stays curated."""

    id = "ff_partner_created"

    def __init__(self, partner_name: str, incident: Incident, admin_url: str) -> None:
        self.partner_name = partner_name
        self.incident = incident
        self.admin_url = admin_url
        super().__init__()

    def get_text(self) -> str:
        return (
            f":heavy_plus_sign: New partner *{self.partner_name}* added for incident "
            f"<{self.incident.status_page_url}|#{self.incident.id}>. Check it is not a "
            f"duplicate of an existing one, then mark it reviewed (or merge it) in <{self.admin_url}|the admin>."
        )


class SlackMessageIncidentChannelArchivedDM(SlackMessageSurface):
    """Sent to whoever archived an incident channel before the incident was closed."""

    id = "ff_incident_channel_archived_dm"

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        return (
            f":file_cabinet: You archived the channel of incident "
            f"<{self.incident.status_page_url}|#{self.incident.id}>, which is still "
            f"{self.incident.status.label}: archiving does not close it in IMPACT. "
            "Ask a Slack admin to unarchive the channel, then close the incident with `/incident close`."
        )

class SlackMessageIncidentEscalatedDM(SlackMessageSurface):
    """Sent to the declarer (and the escalator) when an escalation opens the incident channel."""

    id = "ff_incident_escalated_dm"

    def __init__(self, incident: Incident) -> None:
        self.incident = incident
        super().__init__()

    def get_text(self) -> str:
        conversation = self.incident.conversation
        return (
            f':rotating_light: Incident #{self.incident.id} "{self.incident.title}" was escalated '
            f"to {self.incident.priority.name}. Its incident channel is now open: "
            f"<#{conversation.channel_id}> — join it to follow and coordinate the response."
        )

from __future__ import annotations

import sys

from decouple import Csv

from firefighter.firefighter.settings.settings_utils import config

# can't disable Slack.. yet?
ENABLE_SLACK: bool = True

SLACK_BOT_TOKEN: str = config("SLACK_BOT_TOKEN")
"""The Slack bot token to use."""
SLACK_SIGNING_SECRET: str = config("SLACK_SIGNING_SECRET")
"""The Slack signing secret to use."""

SLACK_INCIDENT_COMMAND: str = config("SLACK_INCIDENT_COMMAND", default="/incident")
"""The Slack slash command to use to create and manage incidents."""
SLACK_INCIDENT_COMMAND_ALIASES: list[str] = config(
    "SLACK_INCIDENT_COMMAND_ALIASES", cast=Csv(), default=""
)
"Comma-separated list of aliases for the incident command."

SLACK_POSTMORTEM_HELP_URL: str | None = config(
    "SLACK_POSTMORTEM_HELP_URL", default=None
)
"""URL to a guide on how to write a postmortem. Useful to point to your own documentation."""

SLACK_INCIDENT_HELP_GUIDE_URL: str | None = config(
    "SLACK_INCIDENT_HELP_GUIDE_URL", default=None
)
"URL to add in the Slack help message (/incident help). Useful to point to your own documentation."
SLACK_SEVERITY_HELP_GUIDE_URL: str | None = config(
    "SLACK_SEVERITY_HELP_GUIDE_URL", default=None
)
"URL to add in the form to choose the priority. Useful to point to your own documentation."
SLACK_EMERGENCY_COMMUNICATION_GUIDE_URL: str | None = config(
    "SLACK_EMERGENCY_COMMUNICATION_GUIDE_URL", default=None
)
"""URL to add in the Slack emergency message. Useful to point to your own documentation."""
SLACK_ROLES_GUIDE_URL: str | None = config("SLACK_ROLES_GUIDE_URL", default=None)
"""URL to a guide describing the incident roles and their responsibilities. Added to the messages reminding a role holder of their ownership. Useful to point to your own documentation."""
SLACK_AI_GUIDELINES_URL: str | None = config("SLACK_AI_GUIDELINES_URL", default=None)
"""URL to your guidelines for AI-assisted analysis and reporting. When set, the message announcing the Incident Commander at the opening of the incident asks them to make sure these guidelines are respected."""
SLACK_EMERGENCY_USERGROUP_ID: str | None = config(
    "SLACK_EMERGENCY_USERGROUP_ID", default=None
)
"""The Slack usergroup ID to use for emergency notifications. If not set, no group will be mentionned in the message."""

SLACK_APP_EMOJI: str = config("SLACK_APP_EMOJI", default=":fire_extinguisher:")
"""Emoji to represent the app in Slack surfaces. Can be an actual emoji, or a string for a custom emoji present in your Workspace, like ":incident_logo:"."""

_is_default_skip_check_cmd = "generate_manifest" in sys.argv
FF_SLACK_SKIP_CHECKS: bool = config(
    "FF_SLACK_SKIP_CHECKS", cast=bool, default=_is_default_skip_check_cmd
)
"""Skip Slack checks. Only use for testing or demo."""

ENABLE_DUST: bool = config("ENABLE_DUST", cast=bool, default=False)
"""Enable the 'Generate post-mortem with Dust' button in incident Slack messages."""
DUST_SLACK_BOT_NAME: str = config("DUST_SLACK_BOT_NAME", default="dust")
"""Slack display name of the Dust app (used to resolve its user ID at runtime)."""

DUST_WEBHOOK_URL: str | None = config("DUST_WEBHOOK_URL", default=None)
"""Dust webhook that triggers the post-mortem agent.

Posting an instruction in the channel and hoping the agent picks it up proved
unreliable; Dust exposes a webhook for this, which is called directly instead.
"""
DUST_WEBHOOK_SECRET: str | None = config("DUST_WEBHOOK_SECRET", default=None)
"""Shared secret signing the webhook payload (HMAC-SHA256, `signature: sha256=<hex>`).

Same scheme as the inbound Jira webhooks (see `api.authentication`), in the
other direction. Fed by Vault; without it the trigger is skipped rather than
sending an unsigned call the webhook would reject anyway.
"""

FF_TIMELINE_SYNC_DEBOUNCE_SECONDS: int = config(
    "FF_TIMELINE_SYNC_DEBOUNCE_SECONDS", cast=int, default=30
)
"""How long to wait after a timeline correction before re-syncing the post-mortem.

Each field of the timeline correction message saves on its own, so a reviewer
fixing four times would otherwise trigger four Jira round trips and four
refreshes of the Key Events message. Corrections are batched into one deferred
sync per window instead.
"""

FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES: int = max(
    0, config("FF_COMMANDER_CALL_REMINDER_INTERVAL_MINUTES", cast=int, default=15)
)
"""An incident of P1 to P3 without a Commander, such as one declared by a machine through the API, is called for: FireFighter asks its responders to take the role, in the incident channel. This is the time between two such calls."""
FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES: int = max(
    0, config("FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES", cast=int, default=120)
)
"""How long the call for a Commander is repeated. Set to 0 to ask only once. A negative value of one of these delays counts as 0."""
FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES: int = max(
    0, config("FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES", cast=int, default=120)
)
"""Time without a Commander after which the incident is escalated: a message in the channel and, if `FF_COMMANDER_CALL_ONCALL_SERVICE` is set, a notification of the on-call. Set to 0 to never escalate."""
FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES: int = max(
    0, config("FF_COMMANDER_CALL_ESCALATION_DELAY_P1_MINUTES", cast=int, default=30)
)
"""Same as `FF_COMMANDER_CALL_ESCALATION_DELAY_MINUTES`, for an incident of the highest priority (P1)."""
FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY: int = max(
    0, config("FF_COMMANDER_CALL_ESCALATION_MAX_PRIORITY", cast=int, default=2)
)
"""Lowest priority that is escalated for lack of a Commander: 2, the default, escalates a P1 or a P2 and never a P3, which only gets the call and its reminders. Set to 3 to escalate every incident that has a channel, to 0 to never escalate."""
FF_COMMANDER_CALL_UNESCALATED_REMINDER_INTERVAL_MINUTES: int = max(
    0,
    config(
        "FF_COMMANDER_CALL_UNESCALATED_REMINDER_INTERVAL_MINUTES", cast=int, default=30
    ),
)
"""Time between two calls for a Commander on an incident that is never escalated (a P3 by default). With no escalation to end them, these calls are repeated until someone takes the role, during office hours only (Monday to Friday, 9:00 to 17:59): `FF_COMMANDER_CALL_REMINDER_DURATION_MINUTES` does not apply. Set to 0 to ask only once."""
FF_COMMANDER_CALL_ONCALL_SERVICE: str = config(
    "FF_COMMANDER_CALL_ONCALL_SERVICE", default=""
)
"""PagerDuty ID of the service whose on-call is notified when an incident is escalated for lack of a Commander, e.g. `PXXXXXX`. Needs `ENABLE_PAGERDUTY`. Empty by default: the escalation is then only a message in the incident channel. An incident category can opt out of this notification (`escalate_to_oncall`), for a team that has no on-call."""

"""Declaration of an incident through the API.

What `POST /incidents` adds around the serializer, so that a machine such as an alerting
webhook can declare an incident (see ADR-0002):

- [prepare_incident_payload][firefighter.api.incident_declaration.prepare_incident_payload]
  turns what the caller sent into what the serializer validates. On request
  (`on_invalid: replace`) it replaces a value it cannot use instead of letting it be rejected.
- [save_not_applicable_impacts][firefighter.api.incident_declaration.save_not_applicable_impacts]
  records the impacts nobody assessed.
- [open_channel_and_ticket][firefighter.api.incident_declaration.open_channel_and_ticket]
  runs, after the answer and in a Celery task, the steps a Slack declaration runs.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Final

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.forms.select_impact import SelectImpactForm
from firefighter.incidents.models import Environment, IncidentCategory, Priority
from firefighter.incidents.models.impact import ImpactLevel, ImpactType, LevelChoices
from firefighter.incidents.models.incident import Incident
from firefighter.incidents.signals import create_incident_conversation

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.db import models

logger = logging.getLogger(__name__)

ON_INVALID_REJECT: Final = "reject"
ON_INVALID_REPLACE: Final = "replace"
ON_INVALID_CHOICES: Final = (ON_INVALID_REJECT, ON_INVALID_REPLACE)

TITLE_MAX_LENGTH: Final = 128
"""Length of `Incident.title`."""
DEDUP_KEY_MAX_LENGTH: Final = 160
"""Length of `Incident.dedup_key`."""
DESCRIPTION_MAX_LENGTH: Final = 1200
"""Length the declaration forms allow for a description. Applied when replacing bad data."""
PRIORITY_VALUE_MAX_DIGITS: Final = 9
"""More digits than a priority value has. A longer value is unknown, before `int()` reads it:
it refuses a text of more than 4300 digits."""
CHANNEL_MAX_PRIORITY_VALUE: Final = 3
"""A Slack channel is opened for P1 to P3, as for a Slack declaration."""
ELLIPSIS: Final = "…"
PLATFORM_ALL: Final = "platform-All"
"""Platform sent to Jira for an incident declared through the API, which carries none."""
SLACK_SPECIAL_SEQUENCE: Final = re.compile(r"<([!@#][^<>]*)>")
"""What Slack renders as a mention: `<!channel>`, `<!here>`, `<!subteam^…>`, `<@U…>`, `<#C…>`."""
SLACK_SPECIAL_OPENING: Final = re.compile(r"<+(?=[!@#])")


def jira_extra_fields_for(environment: Environment) -> dict[str, Any]:
    """The fields of an incident declared through the API that only Jira reads.

    The environments and the platforms, in the shape the declaration form gives them: the
    Jira step receives them, and the incident stores them in `custom_fields`, where the
    post-mortem ticket reads them.
    """
    return {"environments": [environment.value], "platforms": [PLATFORM_ALL]}


def find_open_incident(dedup_key: str | None) -> Incident | None:
    """The open incident that carries this `dedup_key`, if there is one.

    Open means not past Mitigated, as in the constraint on `Incident.dedup_key`.
    """
    if not dedup_key:
        return None
    return (
        Incident.objects.filter(
            dedup_key=dedup_key, _status__lte=IncidentStatus.MITIGATED
        )
        .order_by("created_at")
        .first()
    )


def prepare_incident_payload(data: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Turn what a caller sent into what `IncidentSerializer` validates.

    In both modes:

    - `priority` (`P2`, `2`) is accepted in place of `priority_id`, and `environment` (its
      value, whatever the case, or an alias of `FF_API_ENVIRONMENT_ALIASES`) in place of
      `environment_id`;
    - `created_by_email` is dropped: the creator is the authenticated user.

    With `on_invalid: replace`, a priority, an environment or a category that is missing, empty
    or unknown is replaced by the default of its kind (a priority or a category closed to new
    incidents counts as unknown, and a default closed to them as none), a title, a description
    or a `dedup_key` that is too long is truncated, a missing description is replaced, a blank
    `dedup_key` is dropped, and a line at the end of the description says what was replaced.

    Without it, a priority or a category closed to new incidents is refused, as in the
    declaration forms.

    Args:
        data: The body of the request.

    Raises:
        ValidationError: `on_invalid` is not one of its values, a `priority` or an `environment`
            given by value is unknown or a priority is closed to new incidents (in `reject`
            mode), or the category cannot be used and there is no default category (in
            `replace` mode).

    Returns:
        The payload for the serializer, and the names of the fields that were replaced.
    """
    payload: dict[str, Any] = {key: data[key] for key in data}

    on_invalid = payload.pop("on_invalid", None)
    if _is_blank(on_invalid):
        on_invalid = ON_INVALID_REJECT
    if on_invalid not in ON_INVALID_CHOICES:
        raise ValidationError({
            "on_invalid": [
                f"'{on_invalid}' is not a valid choice. Use one of: {', '.join(ON_INVALID_CHOICES)}."
            ]
        })
    replace = on_invalid == ON_INVALID_REPLACE

    # The creator is the authenticated user, never a value chosen by the caller
    payload.pop("created_by_email", None)
    _neutralise_slack_mentions(payload)

    replaced: list[str] = []
    _prepare_priority(payload, replaced, replace=replace)
    _prepare_environment(payload, replaced, replace=replace)
    _normalize_dedup_key(payload)
    if replace:
        _replace_category(payload, replaced)
        _truncate_title(payload, replaced)
        _drop_blank_dedup_key(payload, replaced)
        _truncate_dedup_key(payload, replaced)
        _finish_description(payload, replaced)
    else:
        _reject_closed_category(payload)
    return payload, replaced


def dedup_key_of(data: Mapping[str, Any]) -> str | None:
    """The `dedup_key` a request is looked up and stored with, or None when it has none.

    The key is read as the serializer stores it: as text, without the spaces around it. With
    `on_invalid: replace` a key that is too long is truncated, here as in
    `prepare_incident_payload`, so that the same request always finds its incident.
    """
    dedup_key = _dedup_key_text(data.get("dedup_key"))
    if not dedup_key:
        return None
    if data.get("on_invalid") == ON_INVALID_REPLACE:
        return _truncated_dedup_key(dedup_key)
    return dedup_key


def _truncated_dedup_key(dedup_key: str) -> str:
    """The key cut to its length, then stripped as the serializer stores it.

    A key cut on a space would otherwise be looked up with the space, and stored without it.
    """
    return dedup_key[:DEDUP_KEY_MAX_LENGTH].strip()


def _dedup_key_text(raw_key: Any) -> str | None:
    """A `dedup_key` as the serializer stores it, or None when it is not a text or a number."""
    if isinstance(raw_key, bool) or not isinstance(raw_key, str | int | float):
        return None
    return str(raw_key).strip()


def _neutralise_slack_mentions(payload: dict[str, Any]) -> None:
    """Keep the title and the description from notifying anyone when they are posted to Slack.

    A caller of a public route must not reach `@channel`, a user group or a person: the angle
    brackets around a Slack special sequence are dropped (`<!channel>` gives `!channel`).
    Nothing else is escaped, as the text is also shown in Jira and in the web UI. Not reported
    as replaced: the caller has nothing to fix.
    """
    for field in ("title", "description"):
        text = payload.get(field)
        if isinstance(text, str):
            payload[field] = _without_slack_mentions(text)


def _without_slack_mentions(text: str) -> str:
    """The text without the Slack special sequences, nested ones included (`<<!here>>`)."""
    previous = None
    while previous != text:
        previous, text = text, SLACK_SPECIAL_SEQUENCE.sub(r"\1", text)
    # An opening left without its closing bracket, such as `<!here`, goes too
    return SLACK_SPECIAL_OPENING.sub("", text)


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _get_by_id[T: models.Model](model: type[T], raw_id: Any) -> T | None:
    """The object with this id, or None when the id is unknown or is not an id at all."""
    try:
        return model._default_manager.filter(pk=raw_id).first()  # noqa: SLF001
    except (DjangoValidationError, ValueError, TypeError):
        return None


def _priority_from_value(raw_value: Any) -> Priority | None:
    """The priority for `P2`, `p2`, `2` or 2."""
    text = str(raw_value).strip().upper().removeprefix("P")
    if not text.isdecimal() or len(text) > PRIORITY_VALUE_MAX_DIGITS:
        return None
    return Priority.objects.filter(value=int(text)).first()


def _environment_from_value(raw_value: Any) -> Environment | None:
    """The environment with this value, whatever the case, or the one this value is an alias of."""
    text = str(raw_value).strip()
    aliases: dict[str, str] = {
        alias.lower(): value
        for alias, value in settings.FF_API_ENVIRONMENT_ALIASES.items()
    }
    aliased = aliases.get(text.lower())
    environment = Environment.objects.filter(value__iexact=aliased or text).first()
    if aliased and environment is None:
        logger.warning(
            f"FF_API_ENVIRONMENT_ALIASES maps '{text}' to '{aliased}', which is not the value of an environment"
        )
    return environment


def _prepare_priority(
    payload: dict[str, Any], replaced: list[str], *, replace: bool
) -> None:
    raw_value = payload.pop("priority", None)
    raw_id = payload.get("priority_id")

    priority: Priority | None = None
    if not _is_blank(raw_id):
        priority = _open_to_creation(
            _get_by_id(Priority, raw_id), "priority_id", replace=replace
        )
        if priority is None and replace and not _is_blank(raw_value):
            # An id that is unknown does not hide a value that is known. The id is not used:
            # the caller is told, as for any value replaced
            priority = _open_to_creation(
                _priority_from_value(raw_value), "priority", replace=replace
            )
            if priority is not None:
                replaced.append("priority_id")
    elif not _is_blank(raw_value):
        priority = _priority_from_value(raw_value)
        if priority is None and not replace:
            raise ValidationError({"priority": [f"Unknown priority '{raw_value}'."]})
        priority = _open_to_creation(priority, "priority", replace=replace)

    if priority is None and replace:
        # A default priority closed to new incidents counts as none
        priority = Priority.objects.filter(default=True, enabled_create=True).first()
        if priority is None:
            # Nothing to replace it with: the serializer rejects the call for its priority
            payload.pop("priority_id", None)
        else:
            replaced.append("priority")
    if priority is not None:
        payload["priority_id"] = str(priority.id)


def _open_to_creation(
    priority: Priority | None, field: str, *, replace: bool
) -> Priority | None:
    """The priority, unless it is closed to new incidents, as the declaration forms filter it.

    A closed priority counts as unknown: it is replaced, or rejected as such.

    Raises:
        ValidationError: The priority is closed to new incidents, in `reject` mode.
    """
    if priority is None or priority.enabled_create:
        return priority
    if replace:
        return None
    raise ValidationError({field: ["This priority is closed to new incidents."]})


def _prepare_environment(
    payload: dict[str, Any], replaced: list[str], *, replace: bool
) -> None:
    raw_value = payload.pop("environment", None)
    raw_id = payload.get("environment_id")

    environment: Environment | None = None
    if not _is_blank(raw_id):
        environment = _get_by_id(Environment, raw_id)
        if environment is None and replace and not _is_blank(raw_value):
            environment = _environment_from_value(raw_value)
            if environment is not None:
                replaced.append("environment_id")
    elif not _is_blank(raw_value):
        environment = _environment_from_value(raw_value)
        if environment is None and not replace:
            raise ValidationError({
                "environment": [f"Unknown environment '{raw_value}'."]
            })

    if environment is None and replace:
        environment = Environment.objects.filter(default=True).first()
        if environment is not None:
            replaced.append("environment")
    if environment is not None:
        payload["environment_id"] = str(environment.id)


def _replace_category(payload: dict[str, Any], replaced: list[str]) -> None:
    """Use the default category in place of one that is missing, unknown or closed to creation."""
    raw_id = payload.get("incident_category_id")
    category = None if _is_blank(raw_id) else _get_by_id(IncidentCategory, raw_id)
    if category is not None and category.enabled_create:
        return

    # A default category closed to new incidents counts as none
    default_category = IncidentCategory.get_default()
    if default_category is None:
        # Nothing to replace it with: sending the incident to an arbitrary team would be worse
        raise ValidationError({
            "incident_category_id": [
                "This incident category cannot be used, and no default incident category is set to replace it."
            ]
        })
    payload["incident_category_id"] = str(default_category.id)
    replaced.append("incident_category")


def _reject_closed_category(payload: dict[str, Any]) -> None:
    """Refuse a category closed to new incidents, as the declaration forms do."""
    raw_id = payload.get("incident_category_id")
    category = None if _is_blank(raw_id) else _get_by_id(IncidentCategory, raw_id)
    if category is not None and not category.enabled_create:
        raise ValidationError({
            "incident_category_id": [
                "This incident category is closed to new incidents."
            ]
        })


def _normalize_dedup_key(payload: dict[str, Any]) -> None:
    """Hand the serializer the key the early lookup used: as text, without spaces around it."""
    dedup_key = _dedup_key_text(payload.get("dedup_key"))
    if dedup_key is not None:
        payload["dedup_key"] = dedup_key


def _drop_blank_dedup_key(payload: dict[str, Any], replaced: list[str]) -> None:
    """A key that is empty identifies nothing: the incident is declared without one."""
    if payload.get("dedup_key") == "":
        del payload["dedup_key"]
        replaced.append("dedup_key")


def _truncate_dedup_key(payload: dict[str, Any], replaced: list[str]) -> None:
    dedup_key = payload.get("dedup_key")
    if isinstance(dedup_key, str) and len(dedup_key) > DEDUP_KEY_MAX_LENGTH:
        payload["dedup_key"] = _truncated_dedup_key(dedup_key)
        replaced.append("dedup_key")


def _truncate_title(payload: dict[str, Any], replaced: list[str]) -> None:
    title = payload.get("title")
    if isinstance(title, str) and len(title.strip()) > TITLE_MAX_LENGTH:
        payload["title"] = title.strip()[: TITLE_MAX_LENGTH - 1] + ELLIPSIS
        replaced.append("title")


def _replacement_note(replaced: list[str]) -> str:
    labels = ", ".join(name.replace("_", " ") for name in replaced)
    return f"\n\nValues replaced by default or truncated when this incident was declared: {labels}."


def _finish_description(payload: dict[str, Any], replaced: list[str]) -> None:
    """Truncate the description if needed, and say at its end what was replaced.

    A missing or empty description is replaced too: the note is then all there is.
    """
    description = payload.get("description")
    if not isinstance(description, str) or not description.strip():
        description = ""
        replaced.append("description")

    note = _replacement_note(replaced) if replaced else ""
    if len(description) + len(note) > DESCRIPTION_MAX_LENGTH:
        replaced.append("description")
        note = _replacement_note(replaced)
        room = DESCRIPTION_MAX_LENGTH - len(note) - 1
        description = description[:room].rstrip() + ELLIPSIS
    payload["description"] = (description + note).strip()


def not_applicable_impacts() -> dict[str, ImpactLevel]:
    """The impacts of an incident nobody assessed: every type of impact at N/A.

    In the shape the declaration forms use, ready for `SelectImpactForm`.
    """
    impacts: dict[str, ImpactLevel] = {}
    for impact_type in ImpactType.objects.all():
        level = impact_type.levels.filter(value=LevelChoices.NONE.value).first()
        if level is not None:
            impacts[f"set_impact_type_{impact_type.value}"] = level
    return impacts


def save_not_applicable_impacts(incident: Incident) -> None:
    """Record every impact of the incident as N/A."""
    SelectImpactForm(not_applicable_impacts()).save(incident=incident)


def _needs_channel(incident: Incident) -> bool:
    return (
        settings.ENABLE_SLACK
        and incident.priority.value <= CHANNEL_MAX_PRIORITY_VALUE
        and not hasattr(incident, "conversation")
    )


def _needs_ticket(incident: Incident) -> bool:
    return settings.ENABLE_RAID and not hasattr(incident, "jira_ticket")


def needs_channel_or_ticket(incident: Incident) -> bool:
    """Whether a step of `open_channel_and_ticket` is still to be done for this incident."""
    return _needs_channel(incident) or _needs_ticket(incident)


def open_channel_and_ticket(incident: Incident, *, final_attempt: bool = False) -> None:
    """Run what a Slack declaration runs once the incident exists.

    The Slack channel for P1 to P3, then the Jira ticket for every priority: the order of
    the Slack declaration, in which the Jira step links the ticket and the channel (bookmark,
    link in the announcement, remote link in Jira). A ticket opened before its channel would
    never be linked to it, as a later run skips the ticket that exists.

    Called after the answer to the caller, by the `api.open_incident_channel_and_ticket`
    task. A step already done is skipped, so that it can run again for the same incident. A
    failure of a step is logged and does not raise: the incident exists whatever happens
    here. When the channel is still missing, the Jira step waits for the next run, except on
    the last one: a ticket without the link to its channel is better than no ticket.

    Args:
        incident: The incident declared through the API.
        final_attempt: No run follows this one: open the ticket even without its channel.
    """
    impacts_data = not_applicable_impacts()
    jira_extra_fields = jira_extra_fields_for(incident.environment)

    if _needs_channel(incident):
        try:
            create_incident_conversation.send(
                "api",
                incident=incident,
                jira_extra_fields=jira_extra_fields,
                impacts_data=impacts_data,
            )
        except Exception:
            logger.exception(
                f"Could not open the Slack channel of incident #{incident.id} declared through the API"
            )

    # Read again: the channel, which the Jira step looks for, was created on another
    # instance of the incident
    incident = Incident.objects.get(pk=incident.pk)
    if not _needs_ticket(incident):
        return
    if _needs_channel(incident) and not final_attempt:
        # Not an error: the task runs again, and the next run opens both in order
        logger.warning(
            f"Jira ticket of incident #{incident.id} declared through the API postponed until its Slack channel exists"
        )
        return
    from firefighter.raid.incident_ticket import (
        JiraIssueMayExistError,
        create_jira_ticket_for_incident,
    )

    try:
        # Retried: an issue created by an attempt that failed afterwards is linked, not
        # created again
        create_jira_ticket_for_incident(
            incident, incident.created_by, impacts_data, jira_extra_fields, retried=True
        )
    except JiraIssueMayExistError as err:
        # The next run links the issue if it exists, or creates it
        logger.log(logging.ERROR if final_attempt else logging.WARNING, str(err))
    except Exception:
        logger.exception(
            f"Could not create the Jira ticket of incident #{incident.id} declared through the API"
        )

"""The post-mortem backends created on mitigation follow their own flags."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.factories import IncidentFactory
from firefighter.incidents.models import Environment, Priority
from firefighter.jira_app.signals.postmortem_created import postmortem_created_handler

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

HANDLER = "firefighter.jira_app.signals.postmortem_created"
SLACK_TASKS = "firefighter.slack.tasks.reminder_postmortem"


@pytest.fixture
def creators(mocker: MockerFixture) -> SimpleNamespace:
    mocker.patch(f"{HANDLER}._update_mitigated_at_timestamp")
    mocker.patch(f"{SLACK_TASKS}.publish_postmortem_reminder")
    mocker.patch(f"{SLACK_TASKS}.publish_fixed_next_actions")
    return SimpleNamespace(
        confluence=mocker.patch(
            f"{HANDLER}._create_confluence_postmortem", return_value=None
        ),
        jira=mocker.patch(f"{HANDLER}._create_jira_postmortem", return_value=None),
    )


def _mitigate_p1_prd() -> None:
    incident = IncidentFactory.build(
        priority=Priority(value=1, name="P1", needs_postmortem=True),
        environment=Environment(value="PRD", name="Production"),
        _status=IncidentStatus.MITIGATED,
    )
    postmortem_created_handler(
        sender="update_status",
        incident=incident,
        incident_update=SimpleNamespace(status=IncidentStatus.MITIGATED),
        updated_fields=["_status"],
    )


@pytest.mark.django_db
def test_runbooks_only_confluence_creates_the_jira_postmortem_only(
    settings: SettingsWrapper, creators: SimpleNamespace
) -> None:
    settings.ENABLE_CONFLUENCE = True
    settings.ENABLE_CONFLUENCE_POSTMORTEM = False
    settings.ENABLE_JIRA_POSTMORTEM = True

    _mitigate_p1_prd()

    creators.jira.assert_called_once()
    creators.confluence.assert_not_called()


@pytest.mark.django_db
def test_both_backends_create_both_postmortems(
    settings: SettingsWrapper, creators: SimpleNamespace
) -> None:
    settings.ENABLE_CONFLUENCE = True
    settings.ENABLE_CONFLUENCE_POSTMORTEM = True
    settings.ENABLE_JIRA_POSTMORTEM = True

    _mitigate_p1_prd()

    creators.jira.assert_called_once()
    creators.confluence.assert_called_once()

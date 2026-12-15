"""`PostMortemManager.create_postmortem_for_incident` follows the post-mortem flags."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from firefighter.confluence.models import PostMortemManager

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

    from firefighter.incidents.models.incident import Incident

MODELS = "firefighter.confluence.models"


@pytest.fixture
def backends(mocker: MockerFixture) -> SimpleNamespace:
    mocker.patch(f"{MODELS}.postmortem_created")
    jira_service = mocker.Mock()
    mocker.patch(f"{MODELS}._get_jira_postmortem_service", return_value=jira_service)
    return SimpleNamespace(
        confluence=mocker.patch.object(
            PostMortemManager, "_create_confluence_postmortem"
        ),
        jira=jira_service.create_postmortem_for_incident,
    )


def test_runbooks_only_confluence_creates_the_jira_postmortem_only(
    settings: SettingsWrapper, backends: SimpleNamespace
) -> None:
    settings.ENABLE_CONFLUENCE = True
    settings.ENABLE_CONFLUENCE_POSTMORTEM = False
    settings.ENABLE_JIRA_POSTMORTEM = True
    incident = cast("Incident", SimpleNamespace(id=1))

    confluence_pm, jira_pm = PostMortemManager.create_postmortem_for_incident(incident)

    backends.confluence.assert_not_called()
    backends.jira.assert_called_once_with(incident)
    assert confluence_pm is None
    assert jira_pm is backends.jira.return_value


def test_both_backends_disabled_raises(
    settings: SettingsWrapper, backends: SimpleNamespace
) -> None:
    settings.ENABLE_CONFLUENCE = True
    settings.ENABLE_CONFLUENCE_POSTMORTEM = False
    settings.ENABLE_JIRA_POSTMORTEM = False

    with pytest.raises(ValueError, match="Both Confluence and Jira post-mortems are disabled"):
        PostMortemManager.create_postmortem_for_incident(
            cast("Incident", SimpleNamespace(id=1))
        )

    backends.confluence.assert_not_called()
    backends.jira.assert_not_called()

"""`Incident.needs_postmortem` follows the post-mortem flags, not the Confluence app.

The Confluence app may be installed for runbooks only
(`ENABLE_CONFLUENCE_POSTMORTEM=False`): it must not make post-mortems required.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.apps import apps

from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.factories import IncidentFactory
from firefighter.incidents.models import Environment, Priority

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from firefighter.incidents.models.incident import Incident


def _p1_prd_incident(status: IncidentStatus = IncidentStatus.MITIGATED) -> Incident:
    return IncidentFactory.build(
        priority=Priority(value=1, name="P1", needs_postmortem=True),
        environment=Environment(value="PRD", name="Production"),
        _status=status,
    )


@pytest.fixture
def confluence_installed():
    with patch.object(apps, "is_installed", return_value=True):
        yield


@pytest.mark.django_db
@pytest.mark.usefixtures("confluence_installed")
class TestNeedsPostmortemFlags:
    @staticmethod
    def test_confluence_app_alone_does_not_require_a_postmortem(
        settings: SettingsWrapper,
    ) -> None:
        """Regression: installing Confluence for runbooks required post-mortems."""
        settings.ENABLE_CONFLUENCE = True
        settings.ENABLE_CONFLUENCE_POSTMORTEM = False
        settings.ENABLE_JIRA_POSTMORTEM = False

        assert _p1_prd_incident().needs_postmortem is False

    @staticmethod
    def test_confluence_postmortems_require_a_postmortem(
        settings: SettingsWrapper,
    ) -> None:
        settings.ENABLE_CONFLUENCE = True
        settings.ENABLE_CONFLUENCE_POSTMORTEM = True
        settings.ENABLE_JIRA_POSTMORTEM = False

        assert _p1_prd_incident().needs_postmortem is True

    @staticmethod
    def test_jira_postmortems_require_a_postmortem(settings: SettingsWrapper) -> None:
        settings.ENABLE_CONFLUENCE = True
        settings.ENABLE_CONFLUENCE_POSTMORTEM = False
        settings.ENABLE_JIRA_POSTMORTEM = True

        assert _p1_prd_incident().needs_postmortem is True

    @staticmethod
    def test_runbooks_only_closure_does_not_ask_for_a_postmortem(
        settings: SettingsWrapper,
    ) -> None:
        settings.ENABLE_CONFLUENCE = True
        settings.ENABLE_CONFLUENCE_POSTMORTEM = False
        settings.ENABLE_CONFLUENCE_RUNBOOKS = True
        settings.ENABLE_JIRA_POSTMORTEM = False

        _, reasons = _p1_prd_incident().can_be_closed

        codes = {code for code, _ in reasons}
        assert "POSTMORTEM_NOT_LINKED" not in codes
        assert "STATUS_NOT_POST_MORTEM" not in codes

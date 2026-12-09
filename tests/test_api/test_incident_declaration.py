"""Tests for the declaration of an incident through `POST /incidents` (ADR-0002).

The route declares a complete incident, for a machine such as an alerting webhook:

- the creator is the authenticated user, never a value of the body;
- `priority` and `environment` are accepted by value;
- the impacts are recorded as N/A, and the Slack channel and the Jira ticket follow the answer;
- by default a value that cannot be used is rejected; with `on_invalid: replace` it is replaced.

The steps that follow the answer (`open_channel_and_ticket`) are patched in the tests of the
route, and tested on their own at the end.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import Permission
from rest_framework.test import APIClient

from firefighter.api.incident_declaration import (
    DESCRIPTION_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    open_channel_and_ticket,
)
from firefighter.incidents.enums import IncidentStatus
from firefighter.incidents.factories import IncidentFactory, UserFactory
from firefighter.incidents.models import (
    Environment,
    Incident,
    IncidentCategory,
    Priority,
)
from firefighter.incidents.models.impact import ImpactType, LevelChoices
from firefighter.incidents.models.user import User

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper
    from pytest_mock import MockerFixture

URL = "/api/v2/firefighter/incidents"
UNKNOWN_ID = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def service_user() -> User:
    """A user allowed to create incidents and nothing else, as an integration would be."""
    user = UserFactory.create()
    user.user_permissions.add(Permission.objects.get(codename="add_incident"))
    return user


@pytest.fixture
def api(service_user: User) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=service_user)
    return client


@pytest.fixture
def follow_up(mocker: MockerFixture) -> MagicMock:
    """What runs after the answer: the Slack channel and the Jira ticket."""
    return mocker.patch("firefighter.api.views.incidents.open_channel_and_ticket")


@pytest.fixture
def category() -> IncidentCategory:
    category = IncidentCategory.objects.filter(
        enabled_create=True, default=False
    ).first()
    assert category is not None
    return category


@pytest.fixture
def default_category() -> IncidentCategory:
    IncidentCategory.objects.filter(default=True).update(default=False)
    category = IncidentCategory.objects.filter(enabled_create=True).last()
    assert category is not None
    category.default = True
    category.save()
    return category


def _body(category: IncidentCategory | None = None, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "Checkout is failing",
        "description": "A monitor is alerting.",
        "priority": "P3",
        "environment": Environment.objects.get(default=True).value,
    }
    if category is not None:
        body["incident_category_id"] = str(category.id)
    body.update(overrides)
    return body


@pytest.mark.django_db
class TestDeclareThroughTheRoute:
    @staticmethod
    def test_declares_a_complete_incident(
        api: APIClient,
        service_user: User,
        category: IncidentCategory,
        follow_up: MagicMock,
    ) -> None:
        response = api.post(URL, _body(category), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority.value == 3
        assert incident.environment == Environment.objects.get(default=True)
        assert incident.incident_category == category
        assert response.json()["replaced"] == []

        # The creator is the user of the token. It has no Slack account, so it holds no
        # role: the incident has no Commander until a responder takes the role.
        assert incident.created_by == service_user
        assert incident.commander is None

        # Every impact is recorded as N/A, before the answer
        levels = [impact.impact_level.value for impact in incident.impacts.all()]
        assert len(levels) == ImpactType.objects.count()
        assert set(levels) == {LevelChoices.NONE.value}

        # The channel and the ticket follow the answer, once
        follow_up.assert_called_once()
        assert follow_up.call_args.args[0].id == incident.id

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_priority_and_environment_by_value(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        environment = Environment.objects.exclude(default=True).first()
        assert environment is not None

        response = api.post(
            URL,
            _body(category, priority=2, environment=environment.value.lower()),
            format="json",
        )

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority.value == 2
        assert incident.environment == environment

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_priority_and_environment_by_id_still_work(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        priority = Priority.objects.get(value=4)
        environment = Environment.objects.get(default=True)
        body = _body(category)
        del body["priority"], body["environment"]
        body["priority_id"] = str(priority.id)
        body["environment_id"] = str(environment.id)

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        assert Incident.objects.get(id=response.json()["id"]).priority == priority

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_the_caller_does_not_choose_the_creator(
        api: APIClient,
        service_user: User,
        category: IncidentCategory,
    ) -> None:
        email = "someone.else@example.com"

        response = api.post(URL, _body(category, created_by_email=email), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.created_by == service_user
        # And no user is created for an email the route does not know
        assert not User.objects.filter(email=email).exists()

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_environment_alias(
        api: APIClient,
        category: IncidentCategory,
        settings: SettingsWrapper,
    ) -> None:
        environment = Environment.objects.exclude(default=True).first()
        assert environment is not None
        settings.FF_API_ENVIRONMENT_ALIASES = {"Somewhere": environment.value}

        response = api.post(
            URL, _body(category, environment="somewhere"), format="json"
        )

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.environment == environment

    @staticmethod
    def test_requires_the_permission_to_create_incidents(
        category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        client = APIClient()
        client.force_authenticate(user=UserFactory.create())

        response = client.post(URL, _body(category), format="json")

        assert response.status_code == 403
        follow_up.assert_not_called()


@pytest.mark.django_db
class TestRejectByDefault:
    @staticmethod
    @pytest.mark.parametrize(
        ("overrides", "field"),
        [
            ({"priority": "P9"}, "priority"),
            ({"priority": "urgent"}, "priority"),
            ({"environment": "nowhere"}, "environment"),
            ({"priority": ""}, "priority_id"),
            ({"environment": None}, "environment_id"),
            ({"incident_category_id": UNKNOWN_ID}, "incident_category_id"),
            ({"incident_category_id": "not-an-id"}, "incident_category_id"),
            ({"title": ""}, "title"),
            ({"title": "x" * (TITLE_MAX_LENGTH + 1)}, "title"),
            ({"on_invalid": "ignore"}, "on_invalid"),
        ],
    )
    def test_a_value_that_cannot_be_used_is_rejected(
        api: APIClient,
        category: IncidentCategory,
        follow_up: MagicMock,
        overrides: dict[str, Any],
        field: str,
    ) -> None:
        before = Incident.objects.count()

        response = api.post(URL, _body(category, **overrides), format="json")

        assert response.status_code == 400, response.content
        assert field in str(response.json())
        assert Incident.objects.count() == before
        follow_up.assert_not_called()

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    def test_a_missing_category_is_rejected(
        api: APIClient,
    ) -> None:
        # Even with a default category: replacing is something the caller asks for
        response = api.post(URL, _body(), format="json")

        assert response.status_code == 400, response.content
        assert "incident_category_id" in str(response.json())

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_body_that_is_not_an_object_is_rejected(
        api: APIClient,
    ) -> None:
        response = api.post(URL, ["not", "an", "object"], format="json")

        assert response.status_code == 400, response.content

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_rejected_call_is_logged_with_its_dedup_key(
        api: APIClient,
        category: IncidentCategory,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("WARNING", logger="firefighter.api.views.incidents"):
            api.post(
                URL,
                _body(category, priority="P9", dedup_key="monitor-42"),
                format="json",
            )

        assert "monitor-42" in caplog.text
        assert "priority" in caplog.text


@pytest.mark.django_db
class TestReplaceOnRequest:
    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_missing_and_unknown_values_get_the_defaults(
        api: APIClient,
        default_category: IncidentCategory,
    ) -> None:
        body = {
            "title": "Checkout is failing",
            "description": "A monitor is alerting.",
            # What a webhook sends for a monitor with no priority and no tag
            "priority": "",
            "environment": "",
            "incident_category_id": "",
            "on_invalid": "replace",
        }

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.priority == Priority.objects.get(default=True)
        assert incident.environment == Environment.objects.get(default=True)
        assert incident.incident_category == default_category
        assert response.json()["replaced"] == [
            "priority",
            "environment",
            "incident_category",
        ]
        # The incident says what was replaced
        assert incident.description.startswith("A monitor is alerting.")
        assert "priority, environment, incident category" in incident.description

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    @pytest.mark.parametrize(
        ("overrides", "replaced"),
        [
            ({"priority": "P9"}, ["priority"]),
            ({"priority_id": UNKNOWN_ID, "priority": None}, ["priority"]),
            ({"environment": "nowhere"}, ["environment"]),
            ({"incident_category_id": UNKNOWN_ID}, ["incident_category"]),
            ({"incident_category_id": "not-an-id"}, ["incident_category"]),
        ],
    )
    def test_an_unknown_value_is_replaced(
        api: APIClient,
        category: IncidentCategory,
        overrides: dict[str, Any],
        replaced: list[str],
    ) -> None:
        body = _body(category, on_invalid="replace", **overrides)

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        assert response.json()["replaced"] == replaced

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_category_closed_to_creation_is_replaced(
        api: APIClient,
        default_category: IncidentCategory,
    ) -> None:
        closed = IncidentCategory.objects.exclude(id=default_category.id).first()
        assert closed is not None
        closed.enabled_create = False
        closed.save()

        response = api.post(URL, _body(closed, on_invalid="replace"), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.incident_category == default_category

    @pytest.mark.usefixtures("follow_up", "default_category")
    @staticmethod
    def test_valid_values_are_kept(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        response = api.post(URL, _body(category, on_invalid="replace"), format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert incident.incident_category == category
        assert incident.priority.value == 3
        assert response.json()["replaced"] == []
        assert incident.description == "A monitor is alerting."

    @staticmethod
    def test_without_a_default_category_the_call_is_rejected(
        api: APIClient, follow_up: MagicMock
    ) -> None:
        IncidentCategory.objects.filter(default=True).update(default=False)
        before = Incident.objects.count()

        response = api.post(URL, _body(on_invalid="replace"), format="json")

        assert response.status_code == 400, response.content
        assert "no default incident category" in str(response.json())
        assert Incident.objects.count() == before
        follow_up.assert_not_called()

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_long_title_and_a_long_description_are_truncated(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        body = _body(
            category,
            on_invalid="replace",
            title="[P3] [Triggered on {service:checkout}] " + "name " * 40,
            description="line\n" * 400,
        )

        response = api.post(URL, body, format="json")

        assert response.status_code == 201, response.content
        incident = Incident.objects.get(id=response.json()["id"])
        assert len(incident.title) == TITLE_MAX_LENGTH
        assert incident.title.startswith("[P3] [Triggered on {service:checkout}]")
        assert len(incident.description) <= DESCRIPTION_MAX_LENGTH
        assert incident.description.endswith("title, description.")
        assert response.json()["replaced"] == ["title", "description"]

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_short_title_is_accepted(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        # The declaration forms ask for 10 characters; the route does not
        response = api.post(
            URL, _body(category, on_invalid="replace", title="Down"), format="json"
        )

        assert response.status_code == 201, response.content

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_an_empty_title_is_still_rejected(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        response = api.post(
            URL, _body(category, on_invalid="replace", title=" "), format="json"
        )

        assert response.status_code == 400, response.content


@pytest.mark.django_db
class TestOneOpenIncidentPerDedupKey:
    @staticmethod
    def test_a_second_call_returns_the_open_incident(
        api: APIClient, category: IncidentCategory, follow_up: MagicMock
    ) -> None:
        body = _body(category, dedup_key="datadog-monitor-1")

        first = api.post(URL, body, format="json")
        second = api.post(URL, body, format="json")

        assert first.status_code == 201, first.content
        assert second.status_code == 200, second.content
        assert second.json()["id"] == first.json()["id"]
        assert Incident.objects.filter(dedup_key="datadog-monitor-1").count() == 1
        # Nothing is created twice: no impacts, no channel, no ticket
        incident = Incident.objects.get(id=first.json()["id"])
        assert incident.impacts.count() == ImpactType.objects.count()
        follow_up.assert_called_once()

    @staticmethod
    def test_the_open_incident_is_returned_before_anything_is_validated(
        api: APIClient, follow_up: MagicMock
    ) -> None:
        existing = IncidentFactory.create(
            dedup_key="datadog-monitor-2", _status=IncidentStatus.OPEN
        )

        response = api.post(
            URL, {"dedup_key": "datadog-monitor-2", "priority": "P9"}, format="json"
        )

        assert response.status_code == 200, response.content
        assert response.json()["id"] == existing.id
        follow_up.assert_not_called()

    @pytest.mark.usefixtures("follow_up")
    @staticmethod
    def test_a_closed_incident_does_not_block_a_new_one(
        api: APIClient,
        category: IncidentCategory,
    ) -> None:
        closed = IncidentFactory.create(
            dedup_key="datadog-monitor-3", _status=IncidentStatus.CLOSED
        )

        response = api.post(
            URL, _body(category, dedup_key="datadog-monitor-3"), format="json"
        )

        assert response.status_code == 201, response.content
        assert response.json()["id"] != closed.id


@pytest.mark.django_db
class TestOpenChannelAndTicket:
    @staticmethod
    def _incident(priority_value: int) -> Incident:
        return IncidentFactory.create(
            priority=Priority.objects.get(value=priority_value),
            created_by=UserFactory.create(),
        )

    @pytest.fixture
    def channel_signal(self, mocker: MockerFixture) -> MagicMock:
        return mocker.patch(
            "firefighter.api.incident_declaration.create_incident_conversation"
        )

    @pytest.fixture
    def jira_step(self, mocker: MockerFixture, settings: SettingsWrapper) -> MagicMock:
        settings.ENABLE_RAID = True
        return mocker.patch(
            "firefighter.raid.incident_ticket.create_jira_ticket_for_incident"
        )

    def test_p3_gets_a_channel_then_a_ticket(
        self, channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        incident = self._incident(3)

        open_channel_and_ticket(incident)

        channel_signal.send.assert_called_once()
        assert channel_signal.send.call_args.kwargs["incident"] == incident
        jira_step.assert_called_once()
        ticket_incident, reporter, impacts, extra_fields = jira_step.call_args.args
        assert ticket_incident == incident
        assert reporter == incident.created_by
        assert {level.value for level in impacts.values()} == {LevelChoices.NONE.value}
        assert extra_fields == {
            "environments": [incident.environment.value],
            "platforms": ["platform-All"],
        }

    def test_p4_gets_a_ticket_and_no_channel(
        self, channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        open_channel_and_ticket(self._incident(4))

        channel_signal.send.assert_not_called()
        jira_step.assert_called_once()

    def test_a_failing_channel_does_not_prevent_the_ticket(
        self, channel_signal: MagicMock, jira_step: MagicMock
    ) -> None:
        channel_signal.send.side_effect = RuntimeError("Slack is down")

        open_channel_and_ticket(self._incident(1))

        jira_step.assert_called_once()

    @pytest.mark.usefixtures("channel_signal")
    def test_a_failing_ticket_is_logged_and_does_not_raise(
        self,
        jira_step: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        jira_step.side_effect = RuntimeError("Jira is down")
        incident = self._incident(2)

        with caplog.at_level("ERROR", logger="firefighter.api.incident_declaration"):
            open_channel_and_ticket(incident)

        assert f"Jira ticket of incident #{incident.id}" in caplog.text

    def test_no_ticket_without_the_raid_app(
        self,
        channel_signal: MagicMock,
        jira_step: MagicMock,
        settings: SettingsWrapper,
    ) -> None:
        settings.ENABLE_RAID = False

        open_channel_and_ticket(self._incident(3))

        channel_signal.send.assert_called_once()
        jira_step.assert_not_called()
